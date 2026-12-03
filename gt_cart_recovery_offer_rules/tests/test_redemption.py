from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError

from .common import RecoveryCase, OFFER
from .test_recovery_workflow import TestRecoveryWorkflow


class TestRedemption(RecoveryCase):
    cart = TestRecoveryWorkflow.cart

    def issued(self):
        order = self.cart()
        offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
        return order, offer

    def applied(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        return order, offer

    def expire(self, offer):
        # Change both dates to preserve the immutable SQL validity constraint.
        self.env.cr.execute('UPDATE gt_cart_recovery_offer SET created_at = %s, expires_at = %s WHERE id = %s',
            [fields.Datetime.now() - timedelta(days=3), fields.Datetime.now() - timedelta(days=1), offer.id])
        offer.invalidate_recordset()

    def transaction(self, order, **values):
        provider = self.env['payment.provider'].create({'name': 'Recovery isolated provider', 'code': 'none', 'company_id': self.company.id})
        method = self.env['payment.method'].create({'name': 'Recovery isolated method', 'code': 'recovery_phase3', 'provider_id': provider.id})
        return self.env['payment.transaction'].create({
            'payment_method_id': method.id, 'provider_id': provider.id,
            'reference': 'RECOVERY-TEST-%s' % order.id, 'amount': order.amount_total,
            'currency_id': order.currency_id.id, 'partner_id': order.partner_invoice_id.id,
            'sale_order_ids': [Command.set(order.ids)], 'operation': 'online_redirect', **values,
        })

    def set_transaction_state(self, tx, state):
        self.env.flush_all()
        self.env.cr.execute('UPDATE payment_transaction SET state = %s WHERE id = %s', [state, tx.id])
        tx.invalidate_recordset()

    def test_credential_guest_proof_rotation_and_revocation(self):
        order, offer = self.issued()
        raw = offer._issue_redemption_token()
        self.assertEqual(len(raw), 43)
        cart_token = order._portal_ensure_token()
        model = self.env[OFFER]
        self.assertFalse(model._authorize_credential(raw, self.website, self.website.user_id))
        self.assertEqual(model._authorize_credential(raw, self.website, self.website.user_id, cart_token), offer)
        self.assertFalse(model._authorize_credential('x' * 43, self.website, self.website.user_id, cart_token))
        self.assertFalse(model._authorize_credential(str(offer.id), self.website, self.website.user_id, cart_token))
        rotated = offer._issue_redemption_token()
        self.assertNotEqual(raw, rotated)
        self.assertFalse(model._authorize_credential(raw, self.website, self.website.user_id, cart_token))
        self.assertTrue(model._authorize_credential(rotated, self.website, self.website.user_id, cart_token))
        offer.action_revoke_credential()
        self.assertFalse(model._authorize_credential(rotated, self.website, self.website.user_id, cart_token))
        self.assertNotIn(raw, str(offer.read()))
        self.assertNotIn('redemption_token_digest', offer._fields)

    def test_authenticated_identity_website_and_company(self):
        order, offer = self.issued()
        portal = self.make_user('redemption-owner', 'base.group_portal')
        # Exact identity, no commercial partner/account-family substitution.
        order.partner_id = portal.partner_id
        # Use a new issue rather than mutate the original protected customer.
        second = self.cart()
        second.partner_id = portal.partner_id
        portal.partner_id.email = 'owner@example.test'
        offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(second)['offer_id'])
        raw = offer._issue_redemption_token()
        model = self.env[OFFER]
        self.assertEqual(model._authorize_credential(raw, self.website, portal), offer)
        self.assertFalse(model._authorize_credential(raw, self.website, self.manager))
        self.assertFalse(model._authorize_credential(raw, self.make_website(self.company), portal))
        other = self.make_company('Credential company')
        self.assertFalse(model._authorize_credential(raw, self.make_website(other), portal))
        self.assertFalse(model._authorize_credential(raw, self.website, self.website.user_id, second._portal_ensure_token()))

    def test_exact_economic_discount_and_idempotence(self):
        order, offer = self.applied()
        self.assertEqual(order.amount_untaxed, 187.5)
        self.assertEqual(offer.actual_discount, 12.5)
        self.assertEqual(offer.application_snapshot['cost'], 150)
        self.assertEqual(offer.application_snapshot['profit'], 37.5)
        self.assertEqual(offer.application_snapshot['margin'], 20)
        self.assertEqual(order._recovery_fingerprint(), offer.cart_fingerprint)
        self.assertEqual(offer.state, 'active')
        self.assertFalse(offer.redeemed_at)
        before = order._recovery_managed_lines()
        self.assertTrue(offer._apply_redemption())
        self.assertEqual(order._recovery_managed_lines(), before)
        self.assertEqual(offer.approved_discount, 12.5)
        self.assertEqual(offer.estimated_cost, 150)

    def test_native_checkout_refresh_preserves_managed_allocation(self):
        self.product.list_price = 200
        order, offer = self.applied()
        before = offer._reward_signature()
        self.assertFalse(order._update_cart_taxes_and_prices())
        order._clear_alerts()
        self.assertEqual(offer._reward_signature(), before)
        self.assertEqual(order.amount_total, 187.5)
        self.assertTrue(offer._validate_checkout())

    def test_expired_and_cancelled_never_apply(self):
        order, offer = self.issued()
        self.expire(offer)
        self.assertFalse(offer._apply_redemption())
        self.assertFalse(order._recovery_managed_lines())
        order, offer = self.issued()
        offer._transition('cancelled', 'TEST_CANCELLED')
        self.assertFalse(offer._apply_redemption())

    def test_current_cost_and_stricter_rule(self):
        for change in ('cost', 'rule', 'website'):
            with self.subTest(change=change), self.env.cr.savepoint():
                order, offer = self.applied()
                if change == 'cost':
                    self.product.standard_price = 160
                elif change == 'rule':
                    self.rule.minimum_margin_percent = 21
                else:
                    self.website.gt_cart_recovery_enabled = False
                with self.assertRaises(ValidationError):
                    offer._validate_checkout()
                offer._invalidate_applied('TEST_UNSAFE')
                self.assertEqual(order.amount_untaxed, 200)
                self.assertFalse(order._recovery_managed_lines())
                self.product.standard_price = 150
                self.rule.minimum_margin_percent = 20
                self.website.gt_cart_recovery_enabled = True

    def test_cart_changes_fail_checkout(self):
        for values in ({'product_uom_qty': 2}, {'price_unit': 201}, {'discount': 1}):
            with self.subTest(values=values), self.env.cr.savepoint():
                order, offer = self.applied()
                (order.order_line - order._recovery_managed_lines()).write(values)
                with self.assertRaises(ValidationError):
                    offer._validate_checkout()

    def test_reward_tampering_and_association_forgery(self):
        order, offer = self.applied()
        for values in ({'price_unit': -30}, {'product_uom_qty': 2}, {'reward_id': False}, {'coupon_id': False}):
            with self.assertRaises(ValidationError):
                order._recovery_managed_lines().write(values)
        with self.assertRaises(AccessError):
            order.write({'gt_recovery_offer_id': False})
        with self.assertRaises(AccessError):
            offer.write({'state': 'redeemed', 'approved_discount': 500})
        with self.assertRaises(ValidationError):
            order.with_context(_gt_recovery_internal=True).write({'state': 'sale'})
        self.env.cr.execute('UPDATE sale_order_line SET price_unit = -40 WHERE id = %s', [order._recovery_managed_lines().id])
        order.order_line.invalidate_recordset()
        with self.assertRaises(ValidationError):
            offer._validate_checkout()

    def test_coupon_cannot_transfer_or_stack(self):
        order, offer = self.applied()
        coupon = offer.managed_coupon_id
        other = self.cart()
        for target in (order, other, self.make_cart(self.line(), website=self.make_website(self.company))):
            self.assertIn('error', target._try_apply_code(coupon.code))
            self.assertIn('error', target._apply_program_reward(coupon.program_id.reward_ids, coupon))
        self.assertIn('error', order._try_apply_code('ORDINARY-COUPON'))
        with self.assertRaises(AccessError):
            coupon.write({'partner_id': self.manager.partner_id.id})
        with self.assertRaises(AccessError):
            coupon.program_id.write({'active': True})

    def test_existing_promotion_preserved(self):
        order, offer = self.issued()
        program = self.env['loyalty.program'].create({'name': 'Legitimate coupon', 'program_type': 'coupons'})
        coupon = self.env['loyalty.card'].create({'program_id': program.id})
        order.applied_coupon_ids = coupon
        self.assertFalse(offer._apply_redemption())
        self.assertEqual(order.applied_coupon_ids, coupon)
        self.assertFalse(order._recovery_managed_lines())

    def test_shipping_excluded(self):
        order = self.cart()
        delivery = self.make_product(cost=5, type='service', name='Shipping')
        order.order_line = [self.line(delivery, price=20, is_delivery=True)]
        offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
        self.assertTrue(offer._apply_redemption())
        self.assertEqual(order.amount_untaxed, 207.5)
        self.assertEqual(offer.actual_discount, 12.5)
        self.assertTrue(order.order_line.filtered('is_delivery') <= order._get_no_effect_on_threshold_lines())

    def test_mixed_and_included_tax_exact_or_rejected_atomically(self):
        for included in (False, True):
            with self.subTest(included=included):
                order = self.cart()
                tax = self.env['account.tax'].create({'name': f'Recovery 10 percent {included}', 'amount': 10, 'amount_type': 'percent',
                    'type_tax_use': 'sale', 'company_id': self.company.id, 'price_include_override': 'tax_included' if included else 'tax_excluded'})
                order.order_line.write({'tax_ids': [Command.set(tax.ids)], 'price_unit': 220 if included else 200})
                offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
                if offer._apply_redemption():
                    self.assertEqual(offer.actual_discount, 12.5)
                    self.assertEqual(order.amount_untaxed, 187.5)
                else:
                    self.assertFalse(order._recovery_managed_lines())
                    self.assertFalse(order.applied_coupon_ids)

    def test_checkout_reservation_exact_amount_and_retry(self):
        order, offer = self.applied()
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.transaction(order, amount=1)
        tx = self.transaction(order)
        reservation = tx._recovery_reservation()
        self.assertEqual(reservation.amount, 187.5)
        self.assertEqual(reservation.snapshot['discount'], 12.5)
        self.assertEqual(offer._reminder_suppression(), 'deferred')
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.transaction(order, reference='SECOND')
        self.set_transaction_state(tx, 'error')
        self.assertTrue(tx._recovery_sync())
        self.assertEqual(reservation.state, 'failed')
        self.assertFalse(offer.redeemed_at)
        retry = self.transaction(order, reference='RETRY')
        self.assertNotEqual(retry, tx)

    def test_payment_freezes_lines_and_cancellation(self):
        order, offer = self.applied()
        self.transaction(order)
        with self.assertRaises(ValidationError):
            (order.order_line - order._recovery_managed_lines()).price_unit = 900
        with self.assertRaises(ValidationError):
            offer._transition('cancelled', 'TEST_RACE')
        with self.assertRaises(ValidationError):
            order.action_cancel()
        with self.assertRaises(ValidationError):
            order.action_confirm()

    def test_preexpiry_transaction_late_authorization_and_redemption(self):
        order, offer = self.applied()
        offer._issue_redemption_token()
        tx = self.transaction(order)
        self.expire(offer)
        self.product.standard_price = 170
        self.set_transaction_state(tx, 'authorized')
        self.assertTrue(tx._recovery_sync())
        self.assertEqual(order.amount_total, 187.5)
        self.assertTrue(offer.margin_review_required)
        tx._check_amount_and_confirm_order()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'redeemed')
        self.assertEqual(offer.final_snapshot['cost'], 150)
        self.assertTrue(offer.token_revoked_at)
        count = self.env['gt.cart.recovery.event'].search_count([('offer_id', '=', offer.id), ('event_type', '=', 'redeemed')])
        tx._check_amount_and_confirm_order()
        order.action_confirm()
        self.assertEqual(self.env['gt.cart.recovery.event'].search_count([('offer_id', '=', offer.id), ('event_type', '=', 'redeemed')]), count)
        self.assertEqual(count, 1)
        self.assertFalse(offer._apply_redemption())

    def test_unexpected_payment_amount_reconciliation(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        self.env.cr.execute('UPDATE payment_transaction SET amount = amount + 1, state = %s WHERE id = %s', ['done', tx.id])
        tx.invalidate_recordset()
        self.assertFalse(tx._recovery_sync())
        self.assertEqual(tx._recovery_reservation().state, 'exception')
        self.assertEqual(tx.state, 'done')  # Preserve native evidence, never refund/cancel.
        self.assertFalse(tx._check_amount_and_confirm_order())
        self.assertFalse(offer.redeemed_at)

    def test_offline_confirmation_and_direct_write_bypass(self):
        order, offer = self.applied()
        with self.assertRaises(ValidationError):
            order.write({'state': 'sale'})
        order.with_user(self.manager).action_confirm()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'redeemed')
        self.assertEqual(offer.final_snapshot['confirmation_evidence'], 'manager_offline')
        self.assertFalse(order.transaction_ids)
        order.action_cancel()
        self.assertEqual(offer.state, 'redeemed')

    def test_security_public_portal_reservations_and_secrets(self):
        order, offer = self.applied()
        self.transaction(order)
        portal = self.make_user('redemption-unrelated', 'base.group_portal')
        for user in (portal, self.website.user_id):
            for model in (OFFER, 'gt.cart.recovery.event', 'gt.cart.recovery.reservation'):
                with self.assertRaises(AccessError):
                    self.env[model].with_user(user).search([])
        with self.assertRaises(AccessError):
            self.env['gt.cart.recovery.reservation'].create({})
        with self.assertRaises(AccessError):
            offer.with_user(self.reader)._issue_redemption_token()

    def test_unused_purchase_is_not_conversion(self):
        order, offer = self.issued()
        offer._issue_redemption_token()
        order.action_confirm()
        self.assertEqual(offer.state, 'cancelled')
        self.assertFalse(offer.redeemed_at)
        self.assertFalse(offer.recovered_order_id)

    def test_provider_processing_valid_and_duplicate(self):
        order, offer = self.applied()
        tx = self.transaction(order)

        def authorized(record, data):
            self.set_transaction_state(record, 'authorized')

        with patch.object(type(tx), '_apply_updates', authorized), patch.object(type(tx), '_extract_amount_data',
                return_value={'amount': 187.5, 'currency_code': order.currency_id.name}):
            tx.with_context(payment_safe_write=True)._process({'fixture': True})
            tx.with_context(payment_safe_write=True)._process({'fixture': True})
        self.assertEqual(tx._recovery_reservation().state, 'authorized')
        tx._check_amount_and_confirm_order()
        self.assertEqual(offer.state, 'redeemed')

    def test_provider_wrong_amount_or_currency_is_exception(self):
        for invalid in ({'amount': 186.5, 'currency_code': self.company.currency_id.name},
                        {'amount': 187.501, 'currency_code': self.company.currency_id.name},
                        {'amount': 187.5, 'currency_code': 'INVALID'}):
            with self.subTest(invalid=invalid):
                order, offer = self.applied()
                tx = self.transaction(order)

                def done(record, data):
                    self.set_transaction_state(record, 'done')

                with patch.object(type(tx), '_apply_updates', done), patch.object(type(tx), '_extract_amount_data', return_value=invalid):
                    tx.with_context(payment_safe_write=True)._process({'fixture': True})
                self.assertEqual(tx._recovery_reservation().state, 'exception')
                self.assertFalse(tx._check_amount_and_confirm_order())
                self.assertFalse(offer.redeemed_at)

    def test_original_identity_and_pricing_context_changes(self):
        for kind in ('partner', 'invoice_partner', 'shipping_partner', 'pricelist', 'currency', 'fiscal_position', 'tax'):
            with self.subTest(kind=kind):
                order, offer = self.applied()
                if kind == 'partner':
                    order.partner_id = self.env['res.partner'].create({'name': 'Different customer'})
                elif kind in ('invoice_partner', 'shipping_partner'):
                    field = 'partner_invoice_id' if kind == 'invoice_partner' else 'partner_shipping_id'
                    order.write({field: self.env['res.partner'].create({'name': 'Different address identity'}).id})
                elif kind == 'pricelist':
                    order.pricelist_id = self.env['product.pricelist'].create({'name': 'Different prices', 'currency_id': order.currency_id.id})
                elif kind == 'currency':
                    currency = self.make_currency(code='ZCR')
                    order.pricelist_id = self.env['product.pricelist'].create({'name': 'Different currency', 'currency_id': currency.id})
                elif kind == 'fiscal_position':
                    order.fiscal_position_id = self.env['account.fiscal.position'].create({'name': 'Different fiscal position'})
                else:
                    tax = self.env['account.tax'].create({'name': 'Changed tax', 'amount': 3, 'type_tax_use': 'sale'})
                    (order.order_line - order._recovery_managed_lines()).tax_ids = tax
                with self.assertRaises(ValidationError):
                    offer._validate_checkout()

    def test_unsupported_tax_allocation_fails_closed(self):
        order = self.cart()
        tax = self.env['account.tax'].create({'name': 'Unsupported fixed tax', 'amount_type': 'fixed', 'amount': 1, 'type_tax_use': 'sale'})
        order.order_line.tax_ids = tax
        offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
        self.assertFalse(offer._apply_redemption())
        self.assertFalse(order.applied_coupon_ids)
        self.assertFalse(order._recovery_managed_lines())

    def test_mixed_tax_product_allocation(self):
        self.customer.email = 'mixed-tax@example.test'
        self.rule.maximum_discount_percent = 15
        first = self.make_product(cost=75, name='Untaxed item')
        second = self.make_product(cost=75, name='Taxed item')
        tax = self.env['account.tax'].create({'name': 'Mixed tax 10', 'amount': 10, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'company_id': self.company.id})
        order = self.make_cart(self.line(first, price=100), self.line(second, price=100, tax_ids=[Command.set(tax.ids)]))
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s',
            [fields.Datetime.now() - timedelta(hours=3), order.id])
        order.invalidate_recordset()
        offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
        self.assertTrue(offer._apply_redemption())
        self.assertEqual(offer.actual_discount, 12.5)
        self.assertEqual(order.amount_untaxed, 187.5)
        self.assertEqual(len(order._recovery_managed_lines()), 2)

    def test_rounding_currencies_apply_exact_approved_amount(self):
        for increment, code in ((0.05, 'QCR'), (1, 'RCR')):
            with self.subTest(increment=increment):
                currency = self.make_currency(rounding=increment, code=code, rate=1)
                order = self.make_cart(self.line(price=200), currency=currency)
                self.customer.email = 'rounding@example.test'
                self.product.standard_price = 150
                self.rule.maximum_discount_percent = 15
                self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s',
                    [fields.Datetime.now() - timedelta(hours=3), order.id])
                order.invalidate_recordset()
                offer = self.env[OFFER].browse(self.env['gt.cart.recovery.service']._generate(order)['offer_id'])
                self.assertTrue(offer._apply_redemption())
                self.assertEqual(offer.actual_discount, offer.approved_discount)
                self.assertGreaterEqual(offer.application_snapshot['margin'], 20)

    def test_expiry_blocks_new_transaction_after_failed_attempt(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        self.set_transaction_state(tx, 'error')
        tx._recovery_sync()
        self.expire(offer)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.transaction(order, reference='EXPIRED-RETRY')
        self.assertFalse(offer.redeemed_at)

    def test_synchronous_gateway_and_token_flows_fail_closed(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        with self.assertRaises(ValidationError):
            tx._charge_with_token()
        # Provider-neutral fixture, no external gateway request is made.
        self.env.cr.execute("UPDATE payment_provider SET code = 'unsupported_gateway' WHERE id = %s", [tx.provider_id.id])
        tx.provider_id.invalidate_recordset()
        tx.invalidate_recordset()
        with self.assertRaises(ValidationError):
            tx._get_processing_values()

    def test_recovery_url_log_redaction(self):
        import logging
        from ..controllers.log_redaction import RecoveryURLFilter
        record = logging.LogRecord('werkzeug', logging.INFO, '', 1,
            'GET /shop/cart/recovery/%s?access_token=%s HTTP/1.1', ('a' * 43, 'cart-secret'), None)
        record.colored_message = record.getMessage()
        record.http_request_line = record.getMessage()
        self.assertTrue(RecoveryURLFilter().filter(record))
        self.assertNotIn('a' * 43, record.getMessage())
        self.assertNotIn('cart-secret', record.getMessage())
        self.assertNotIn('cart-secret', record.colored_message)
        self.assertNotIn('a' * 43, record.http_request_line)

    def test_payment_rpc_context_cannot_forge_evidence(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        for values in ({'amount': 1}, {'state': 'done'}, {'sale_order_ids': [Command.clear()]}):
            with self.assertRaises(AccessError):
                tx.with_context(payment_safe_write=True, _gt_recovery_internal=True).write(values)
        with self.assertRaises(ValidationError):
            tx.action_confirm()
        self.assertFalse(offer.redeemed_at)

    def test_public_order_mutation_checks_access_before_locks(self):
        order, offer = self.applied()
        public_order = order.with_user(self.website.user_id)
        with patch.object(type(order), '_recovery_lock_cart', side_effect=AssertionError('Unauthorized row lock')):
            with self.assertRaises(AccessError):
                public_order.write({'partner_id': self.manager.partner_id.id})
            with self.assertRaises(AccessError):
                public_order.action_confirm()

    def test_sudo_portal_confirmation_does_not_become_offline_manager(self):
        from types import SimpleNamespace
        from ..models import redemption_order
        order, offer = self.applied()
        public_env = order.with_user(self.website.user_id).env
        with patch.object(redemption_order, 'request', SimpleNamespace(env=public_env)):
            with self.assertRaises(AccessError):
                order.sudo().action_confirm()
        self.assertFalse(offer.redeemed_at)
