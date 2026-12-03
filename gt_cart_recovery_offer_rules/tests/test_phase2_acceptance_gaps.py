from odoo import fields
from odoo.exceptions import AccessError
from .common import RecoveryCase, OFFER
from . import test_recovery_workflow as workflow


class TestRecoveryAcceptanceGaps(RecoveryCase):
    cart = workflow.TestRecoveryWorkflow.cart

    def test_mixed_batch_repeated_generation(self):
        first, second = self.cart(), self.cart()
        second.partner_id = self.env['res.partner'].create({'name': 'Missing email customer'})
        service = self.env['gt.cart.recovery.service']
        result = service._process_batch(after_id=first.id - 1, limit=2, generate=True)
        self.assertEqual(result['scanned'], 2)
        self.assertEqual(result['offers_generated'], 1)
        self.assertEqual(result['ineligible'], 1)
        result = service._process_batch(after_id=first.id - 1, limit=2, generate=True)
        self.assertEqual(result['offers_generated'], 0)
        self.assertEqual(result['existing_offers'], 1)

    def test_public_portal_wizard_denied(self):
        portal = self.make_user('phase2-portal', 'base.group_portal')
        for actor in (self.website.user_id, portal):
            with self.assertRaises(AccessError):
                self.env['gt.cart.recovery.evaluate.wizard'].with_user(actor).search([])

    def test_redeemed_cart_not_reissued(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        # Phase 3 redemption is reserved; seed historical state only for this guard test.
        self.env.cr.execute("UPDATE gt_cart_recovery_offer SET state = 'redeemed' WHERE id = %s", [offer.id])
        offer.invalidate_recordset()
        self.assertEqual(service._generate(cart)['reason_code'], 'ABANDONMENT_EPISODE_ALREADY_PROCESSED')
        self.assertEqual(self.env[OFFER].search_count([('original_order_id', '=', cart.id)]), 1)

    def test_internal_writes_preserve_exact_activity_and_episode(self):
        cart = self.cart()
        activity, episode = cart.gt_recovery_activity_at, cart.gt_recovery_episode
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        service._generate(cart)
        offer._revalidate()
        offer._transition('cancelled', 'Manager cancellation for test')
        self.rule.maximum_discount_percent = 14
        service._generate(cart)
        self.assertEqual(cart.gt_recovery_activity_at, activity)
        self.assertEqual(cart.gt_recovery_episode, episode)

    def test_ineligible_product_category_no_fallback(self):
        cart = self.cart()
        category = self.env['product.category'].create({'name': 'Excluded service fixture'})
        self.product.categ_id = category
        self.rule.excluded_category_ids = category
        self.make_rule(active=True, sequence=100, minimum_margin_percent=0)
        result = self.env['gt.cart.recovery.service']._generate(cart)
        self.assertEqual(result['reason_code'], 'EXCLUDED_PRODUCT_CATEGORY')
        self.assertFalse(self.env[OFFER].search([('original_order_id', '=', cart.id)]))

    def test_missing_cost_prevents_generation(self):
        cart = self.cart()
        self.product.standard_price = 0
        result = self.env['gt.cart.recovery.service']._generate(cart)
        self.assertEqual(result['reason_code'], 'MISSING_PRODUCT_COST')
        self.assertFalse(self.env[OFFER].search([('original_order_id', '=', cart.id)]))


    def test_customer_return_does_not_cancel_unchanged_offer(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at = %s WHERE id = %s',
                            [fields.Datetime.now(), cart.id])
        cart.invalidate_recordset()
        self.assertTrue(offer._revalidate()['eligible'])
        self.assertEqual(offer.state, 'active')

    def test_issued_unit_price_change(self):
        cart = self.cart()
        service = self.env['gt.cart.recovery.service']
        offer = self.env[OFFER].browse(service._generate(cart)['offer_id'])
        original = offer.cart_fingerprint
        cart.order_line.price_unit = 201
        self.assertEqual(offer._revalidate()['reason_code'], 'CART_CHANGED')
        self.assertEqual(offer.state, 'cancelled')
        self.assertEqual(offer.cart_fingerprint, original)

    def test_outcome_classifications(self):
        service = self.env['gt.cart.recovery.service']
        self.assertEqual(service._result('PAYMENT_STATUS_UNKNOWN')['outcome'], 'deferred')
        self.assertEqual(service._result('CURRENCY_CONVERSION_FAILED')['outcome'], 'failure')
        self.assertEqual(service._result('EMAIL_INVALID')['classification'], 'invalid_for_current_contents')
        self.assertEqual(service._result('NO_SAFE_DISCOUNT')['classification'], 'business_rejection')
