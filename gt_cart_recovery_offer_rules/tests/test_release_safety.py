from odoo.exceptions import UserError
from .test_redemption import TestRedemption
from .common import RecoveryCase
from ..hooks import uninstall_hook
from ..models.redemption import internal


class TestReleaseSafety(RecoveryCase):
    cart = TestRedemption.cart
    issued = TestRedemption.issued
    applied = TestRedemption.applied
    transaction = TestRedemption.transaction

    def test_uninstall_blocks_inflight_payment_without_cleanup(self):
        order, offer = self.applied()
        self.transaction(order)
        coupon = offer.managed_coupon_id
        with self.assertRaises(UserError):
            uninstall_hook(self.env)
        self.assertEqual(order.amount_total, 187.5)
        self.assertEqual(offer.managed_coupon_id, coupon)
        self.assertTrue(order._recovery_managed_lines())

    def test_uninstall_blocks_uncertain_delivery_without_cleanup(self):
        order, offer = self.issued()
        reminder = self.env['gt.cart.recovery.reminder']._schedule(order, offer=offer)
        reminder._update({'state': 'delivery_uncertain'})
        with self.assertRaises(UserError):
            uninstall_hook(self.env)
        self.assertEqual(reminder.state, 'delivery_uncertain')
        self.assertTrue(offer.exists())

    def test_uninstall_blocks_done_payment_before_order_finalization(self):
        order, offer = self.applied()
        transaction = self.transaction(order)
        internal(transaction).with_context(payment_safe_write=True)._set_done()
        self.assertTrue(transaction._recovery_sync())
        self.assertEqual(transaction._recovery_reservation().state, 'done')
        self.assertEqual(order.state, 'draft')
        with self.assertRaises(UserError):
            uninstall_hook(self.env)
        self.assertEqual(order.amount_total, 187.5)
        self.assertTrue(order._recovery_managed_lines())

    def test_uninstall_disables_credentials_and_preserves_confirmed_sale(self):
        order, offer = self.applied()
        offer._issue_redemption_token()
        order.with_user(self.manager).action_confirm()
        coupon = offer.managed_coupon_id
        code = coupon.code
        total = order.amount_total
        lines = order.order_line.ids
        uninstall_hook(self.env)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.amount_total, total)
        self.assertEqual(order.order_line.ids, lines)
        self.assertFalse(coupon.active)
        self.assertFalse(coupon.program_id.active)
        self.assertNotEqual(coupon.code, code)
        self.env.cr.execute("SELECT to_regclass('gt_cart_recovery_secret')")
        self.assertIsNone(self.env.cr.fetchone()[0])

    def test_uninstall_removes_editable_cart_reward(self):
        order, offer = self.applied()
        coupon = offer.managed_coupon_id
        uninstall_hook(self.env)
        self.assertFalse(order._recovery_offer())
        self.assertFalse(order.order_line.filtered('is_reward_line'))
        self.assertEqual(order.amount_total, 200)
        self.assertFalse(coupon.active)
