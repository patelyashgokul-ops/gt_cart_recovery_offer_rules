from datetime import timedelta
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from .common import RecoveryCase, OFFER


class TestRecoveryWorkflow(RecoveryCase):
    def cart(self):
        self.customer.email = 'recovery@example.test'
        self.product.standard_price = 150
        self.rule.maximum_discount_percent = 15
        cart = self.make_cart(self.line(price=200))
        # Safe fixture only: activity cannot be forged through public ORM write.
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s',
                            [fields.Datetime.now() - timedelta(hours=3), cart.id])
        cart.invalidate_recordset()
        return cart

    def test_positive_generation_and_idempotence(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        total = cart.amount_total
        result = service._generate(cart)
        self.assertTrue(result['eligible'], result)
        self.assertEqual(result['approved_discount'], 12.5)
        offer = self.env[OFFER].browse(result['offer_id'])
        self.assertEqual(offer.state, 'active')
        self.assertEqual(offer.estimated_final_margin_percent, 20)
        self.assertEqual(cart.amount_total, total)
        self.assertEqual(service._generate(cart)['offer_id'], offer.id)
        self.assertEqual(self.env[OFFER].search_count([('original_order_id', '=', cart.id)]), 1)
        self.assertLess(cart.gt_recovery_activity_at, fields.Datetime.now() - timedelta(hours=2))
        self.assertEqual(offer.cart_fingerprint, cart._recovery_fingerprint())

    def test_changed_cart_invalidated(self):
        cart = self.cart()
        result = self.env['gt.cart.recovery.service']._generate(cart)
        offer = self.env[OFFER].browse(result['offer_id'])
        snapshot = offer.estimated_cost
        cart.order_line.write({'product_uom_qty': 2, 'price_unit': 200})
        self.assertEqual(offer._revalidate()['reason_code'], 'CART_CHANGED')
        self.assertEqual(offer.state, 'cancelled')
        self.assertEqual(offer.estimated_cost, snapshot)
        self.assertEqual(self.env['gt.cart.recovery.service']._generate(cart)['reason_code'],
                         'ABANDONMENT_EPISODE_ALREADY_PROCESSED')

    def test_detection_and_authorization(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        self.customer.email = False
        self.assertEqual(service._evaluate(cart)['reason_code'], 'EMAIL_MISSING')
        self.customer.email = 'invalid'
        self.assertEqual(service._evaluate(cart)['reason_code'], 'EMAIL_INVALID')
        self.customer.email = 'recovery@example.test'
        cart.website_id.gt_cart_recovery_enabled = False
        self.assertEqual(service._evaluate(cart)['reason_code'], 'WEBSITE_DISABLED')
        with self.assertRaises(AccessError):
            service.with_user(self.reader)._generate(cart)

    def test_expiry_and_terminal_transition(self):
        cart = self.cart()
        result = self.env['gt.cart.recovery.service']._generate(cart)
        offer = self.env[OFFER].browse(result['offer_id'])
        from freezegun import freeze_time
        with freeze_time(offer.expires_at + timedelta(seconds=1)):
            self.assertEqual(offer._revalidate()['reason_code'], 'OFFER_EXPIRED')
            self.assertEqual(self.env['gt.cart.recovery.service']._generate(cart)['reason_code'],
                             'ABANDONMENT_EPISODE_ALREADY_PROCESSED')
        with self.assertRaises(ValidationError):
            offer._transition('active', 'forbidden')
    def test_recent_activity_and_nonwebsite(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s', [fields.Datetime.now(), cart.id])
        cart.invalidate_recordset()
        self.assertEqual(service._evaluate(cart)['reason_code'], 'CART_NOT_ABANDONED')
        with self.assertRaises(AccessError):
            cart.write({'gt_recovery_episode': 'forged'})
        cart.website_id = False
        self.assertEqual(service._evaluate(cart)['reason_code'], 'INVALID_CART')

    def test_no_rule_and_priority_rejection(self):
        cart = self.cart()
        self.rule.write({'sequence': 1, 'minimum_margin_percent': 30})
        self.make_rule(active=True, sequence=2, minimum_margin_percent=0)
        service = self.env['gt.cart.recovery.service']
        self.assertEqual(service._evaluate(cart)['reason_code'], 'BELOW_MINIMUM_MARGIN')
        self.env['gt.cart.recovery.rule'].search([('website_id', '=', self.website.id)]).active = False
        self.assertEqual(service._evaluate(cart)['reason_code'], 'NO_MATCHING_RULE')

    def test_zero_discount_reminder_and_audit_deduplication(self):
        cart = self.cart()
        self.rule.write({'maximum_discount_percent': 0, 'no_discount_reminder_enabled': True})
        service = self.env['gt.cart.recovery.service']
        result = service._generate(cart)
        self.assertEqual(result['reason_code'], 'NO_SAFE_DISCOUNT')
        self.assertTrue(result['reminder_eligible'])
        self.assertFalse(self.env[OFFER].search([('original_order_id', '=', cart.id)]))
        events = self.env['gt.cart.recovery.event'].search([('sale_order_id', '=', cart.id)])
        service._generate(cart)
        self.assertEqual(self.env['gt.cart.recovery.event'].search([('sale_order_id', '=', cart.id)]), events)

    def test_cost_and_rule_changes(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        self.product.standard_price = 160
        self.assertFalse(offer._revalidate()['eligible'])
        self.assertEqual(offer.state, 'cancelled')
        self.assertEqual(offer.estimated_cost, 150)

    def test_disabled_rule_and_purchase(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        self.rule.active = False
        self.assertFalse(offer._revalidate()['eligible'])
        self.assertEqual(offer.state, 'cancelled')
        self.rule.active = True
        another = self.cart()
        offer = self.env[OFFER].browse(service._generate(another)['offer_id'])
        another.action_confirm()
        self.assertEqual(offer.state, 'cancelled')
        self.assertEqual(offer.cancellation_reason, 'PURCHASE_COMPLETED_WITHOUT_OFFER')
        self.assertEqual(offer._revalidate()['reason_code'], 'OFFER_NOT_ACTIVE')
        self.assertEqual(offer.state, 'cancelled')
        self.assertFalse(offer.redeemed_at)
        self.assertEqual(service._generate(another)['reason_code'], 'ORDER_ALREADY_CONFIRMED')

    def test_manager_wizard(self):
        cart = self.cart()
        wizard = self.env['gt.cart.recovery.evaluate.wizard'].with_user(self.manager).create({'order_id': cart.id})
        wizard.action_evaluate()
        self.assertEqual(wizard.maximum_safe_discount, 12.5)
        self.assertFalse(self.env[OFFER].search([('original_order_id', '=', cart.id)]))
        wizard.action_generate()
        self.assertEqual(wizard.offer_id.approved_discount, 12.5)
        wizard.cancellation_reason = 'Customer requested cancellation'
        wizard.action_cancel_offer()
        self.assertEqual(wizard.offer_id.state, 'cancelled')
        with self.assertRaises(AccessError):
            self.env['gt.cart.recovery.evaluate.wizard'].with_user(self.reader).create({'order_id': cart.id})

    def test_bounded_batch_progress(self):
        first, second = self.cart(), self.cart()
        service = self.env['gt.cart.recovery.service']
        result = service._process_batch(after_id=first.id - 1, limit=1)
        self.assertEqual(result['scanned'], 1)
        self.assertEqual(result['next_id'], first.id)
        self.assertEqual(service._process_batch(after_id=result['next_id'], limit=1)['next_id'], second.id)
    def test_payment_fail_closed_states(self):
        from unittest.mock import patch
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        for states, code in [({'draft'}, 'PAYMENT_IN_PROGRESS'), ({'pending'}, 'PAYMENT_IN_PROGRESS'),
                             ({'authorized'}, 'PAYMENT_ALREADY_COMPLETED'), ({'done'}, 'PAYMENT_ALREADY_COMPLETED'),
                             ({'unrecognized'}, 'PAYMENT_STATUS_UNKNOWN')]:
            with self.subTest(states=states), patch.object(type(service), '_payment_states', return_value=states):
                self.assertEqual(service._evaluate(cart)['reason_code'], code)

    def test_blacklist_anonymous_empty_and_states(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        blacklist = self.env['mail.blacklist'].create({'email': self.customer.email})
        self.assertEqual(service._evaluate(cart)['reason_code'], 'COMMUNICATION_OPT_OUT')
        blacklist.active = False
        partner = cart.partner_id
        cart.partner_id = self.website.user_id.partner_id
        self.assertEqual(service._evaluate(cart)['reason_code'], 'CUSTOMER_MISSING')
        cart.partner_id = partner
        cart.order_line.unlink()
        self.assertEqual(service._evaluate(cart)['reason_code'], 'EMPTY_CART')
        cart.action_cancel()
        self.assertEqual(service._evaluate(cart)['reason_code'], 'ORDER_CANCELLED')

    def test_cross_company_wizard_and_generation(self):
        other = self.make_company()
        website = self.make_website(other)
        cart = self.make_cart(self.line(), website=website)
        service = self.env['gt.cart.recovery.service'].with_user(self.manager)
        with self.assertRaises(AccessError):
            service._generate(cart)
        wizard = self.env['gt.cart.recovery.evaluate.wizard'].with_user(self.manager).create({'order_id': cart.id})
        with self.assertRaises(AccessError):
            wizard.action_evaluate()

    def test_fingerprint_commercial_changes(self):
        cart = self.cart()
        fingerprint = cart._recovery_fingerprint()
        cart.client_order_ref = 'Internal metadata'
        self.assertEqual(cart._recovery_fingerprint(), fingerprint)
        cart.order_line.price_unit = 201
        self.assertNotEqual(cart._recovery_fingerprint(), fingerprint)
    def test_verified_activity_creates_new_episode(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from freezegun import freeze_time
        from ..models import sale_order as recovery_sale_order
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        first = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        first._transition('cancelled', 'Manager cancellation for test')
        fake_request = SimpleNamespace(session={'sale_order_id': cart.id}, env=SimpleNamespace(website=cart.website_id))
        with patch.object(recovery_sale_order, 'request', fake_request):
            cart._recovery_touch_customer_activity()
        episode = cart.gt_recovery_episode
        self.assertTrue(episode)
        self.assertEqual(service._evaluate(cart)['reason_code'], 'CART_NOT_ABANDONED')
        with freeze_time(cart.gt_recovery_activity_at + timedelta(hours=3)):
            second = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        self.assertNotEqual(second.id, first.id)
        self.assertEqual(second.episode_key, episode)
        self.assertEqual(first.state, 'cancelled')
        self.assertEqual(cart.gt_recovery_episode, episode)

    def test_batch_recoverable_failure_isolated(self):
        from unittest.mock import patch
        first, second = self.cart(), self.cart()
        service = self.env['gt.cart.recovery.service']
        original = type(service)._generate
        def generate(instance, order):
            if order.id == first.id:
                raise ValidationError('Injected recoverable processing failure')
            return original(instance, order)
        with patch.object(type(service), '_generate', generate):
            result = service._process_batch(after_id=first.id - 1, limit=2, generate=True)
        self.assertEqual(result['failures'], 1)
        self.assertEqual(result['offers_generated'], 1)
        self.assertEqual(self.env[OFFER].search_count([('original_order_id', '=', first.id)]), 0)
        self.assertEqual(self.env[OFFER].search_count([('original_order_id', '=', second.id), ('state', '=', 'active')]), 1)
    def test_native_payment_transactions(self):
        from odoo import Command
        cart = self.cart()
        provider = self.env['payment.provider'].create({'name': 'Recovery test provider', 'code': 'none', 'company_id': self.company.id})
        method = self.env['payment.method'].create({'name': 'Recovery test method', 'code': 'recovery_test', 'provider_id': provider.id})
        tx = self.env['payment.transaction'].create({
            'payment_method_id': method.id, 'provider_id': provider.id,
            'reference': 'Recovery native payment test', 'operation': 'online_redirect',
            'partner_id': self.customer.id, 'amount': cart.amount_total,
            'currency_id': cart.currency_id.id, 'sale_order_ids': [Command.set(cart.ids)],
        })
        service = self.env['gt.cart.recovery.service'].with_user(self.manager)
        self.assertEqual(service._evaluate(cart)['reason_code'], 'PAYMENT_IN_PROGRESS')
        for state, code in [('pending', 'PAYMENT_IN_PROGRESS'), ('authorized', 'PAYMENT_ALREADY_COMPLETED'),
                            ('done', 'PAYMENT_ALREADY_COMPLETED')]:
            # Fixture state writes do not contact a provider or invoke post-processing.
            self.env.cr.execute('UPDATE payment_transaction SET state = %s WHERE id = %s', [state, tx.id])
            tx.invalidate_recordset(['state'])
            self.assertEqual(service._evaluate(cart)['reason_code'], code)
    def test_current_currency_limits(self):
        self.customer.email = 'recovery@example.test'
        self.product.standard_price = 50
        self.rule.maximum_discount_percent = 15
        currency = self.make_currency(rate=2, code='XP2')
        self.env['res.currency.rate'].create({'name': fields.Date.today(), 'currency_id': currency.id,
                                              'company_id': self.company.root_id.id, 'rate': 3})
        cart = self.make_cart(self.line(price=200), currency=currency)
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s',
                            [fields.Datetime.now() - timedelta(hours=3), cart.id])
        cart.invalidate_recordset()
        service = self.env['gt.cart.recovery.service']
        self.rule.minimum_cart_amount = 75
        self.assertEqual(service._evaluate(cart)['reason_code'], 'NO_MATCHING_RULE')
        self.rule.minimum_cart_amount = 60
        result = service._generate(cart)
        self.assertTrue(result['eligible'], result)
        offer = self.env[OFFER].browse(result['offer_id'])
        self.assertEqual(offer.rate_context['multiplier'], 3)
        self.assertEqual(offer.approved_discount, 12.5)

    def test_existing_offer_configuration_and_promotion_invalidation(self):
        from odoo import Command
        service = self.env['gt.cart.recovery.service']
        for mode in ('website', 'margin', 'promotion'):
            with self.subTest(mode=mode):
                self.website.gt_cart_recovery_enabled = True
                self.rule.minimum_margin_percent = 20
                cart = self.cart()
                offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
                if mode == 'website':
                    self.website.gt_cart_recovery_enabled = False
                elif mode == 'margin':
                    self.rule.minimum_margin_percent = 24
                else:
                    discount = self.make_product(cost=1, name='Existing order discount')
                    self.company.sale_discount_product_id = discount
                    cart.order_line = [self.line(discount, price=-1)]
                self.assertFalse(offer._revalidate()['eligible'])
                self.assertEqual(offer.state, 'cancelled')
                self.assertEqual(offer.approved_discount, 12.5)
                with self.assertRaises(AccessError):
                    offer.with_user(self.reader).action_cancel()

