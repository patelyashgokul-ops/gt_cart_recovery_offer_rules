from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from .common import RecoveryCase
from .test_redemption import TestRedemption
from ..models.payment_preparation import DeferredProviderWrites


class TestPaymentPreparation(RecoveryCase):
    cart = TestRedemption.cart
    issued = TestRedemption.issued
    applied = TestRedemption.applied
    transaction = TestRedemption.transaction
    expire = TestRedemption.expire

    def test_claim_is_single_use_and_revalidates(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        reservation = tx._recovery_reservation()
        key = reservation._claim_preparation()
        self.assertEqual(len(key), 64)
        self.assertEqual(reservation.preparation_state, 'started')
        self.assertTrue(reservation.initiated_at)
        with self.assertRaises(ValidationError):
            reservation._claim_preparation()
        with self.assertRaises(ValidationError):
            offer.action_release_unstarted_payment()

    def test_unsafe_or_expired_reservation_never_starts(self):
        for change in ('cost', 'expiry'):
            with self.subTest(change=change):
                order, offer = self.applied()
                tx = self.transaction(order)
                reservation = tx._recovery_reservation()
                if change == 'cost':
                    self.product.standard_price = 190
                else:
                    self.expire(offer)
                with self.assertRaises(ValidationError):
                    reservation._claim_preparation()
                self.assertEqual(reservation.preparation_state, 'reserved')
                self.assertTrue(reservation._cancel_uninitiated())
                offer._invalidate_applied('CHECKOUT_REJECTED')
                self.assertFalse(order._recovery_managed_lines())
                self.assertEqual(order.amount_untaxed, 200)
                self.product.standard_price = 150

    def test_provider_writes_are_deferred_and_narrow(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        reservation = tx._recovery_reservation()
        key = reservation._claim_preparation()
        buffer = DeferredProviderWrites(tx.id, tx.provider_id.id)

        def provider_values(record, values):
            record.write({'provider_reference': 'prepared-native-reference'})
            self.env.cr.execute('SELECT provider_reference FROM payment_transaction WHERE id = %s', [record.id])
            self.assertFalse(self.env.cr.fetchone()[0])
            self.assertEqual(record.provider_reference, 'prepared-native-reference')
            return {'fixture_value': True}

        with patch.object(type(tx), '_get_specific_processing_values', provider_values):
            values = tx._recovery_provider_values(buffer)
        self.assertTrue(values['fixture_value'])
        tx.invalidate_recordset()
        self.assertFalse(tx.provider_reference)
        reservation._finish_preparation(key, buffer)
        self.assertEqual(tx.provider_reference, 'prepared-native-reference')
        self.assertEqual(reservation.preparation_state, 'ready')
        with self.assertRaises(ValidationError):
            buffer.defer(tx, {'amount': 1})
        with self.assertRaises(AccessError):
            tx.with_context(payment_safe_write=True, _gt_provider_preparation=True).write({'provider_reference': 'forged'})

    def test_uncertain_preparation_is_held_for_review(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        reservation = tx._recovery_reservation()
        key = reservation._claim_preparation()
        reservation._preparation_exception(key)
        reservation._preparation_exception(key)
        self.assertEqual(reservation.state, 'exception')
        self.assertEqual(offer.exception_reason, 'PAYMENT_PREPARATION_EXCEPTION')
        self.assertFalse(offer.redeemed_at)
        self.assertEqual(self.env['gt.cart.recovery.event'].search_count([
            ('offer_id', '=', offer.id), ('reason_code', '=', 'PAYMENT_PREPARATION_EXCEPTION')]), 1)

    def test_release_requires_manager_and_cannot_touch_started_provider(self):
        order, offer = self.applied()
        tx = self.transaction(order)
        with self.assertRaises(AccessError):
            offer.with_user(self.reader).action_release_unstarted_payment()
        offer.with_user(self.manager).action_release_unstarted_payment()
        self.assertEqual(tx.state, 'cancel')
        self.assertFalse(offer._protected_reservation())
        self.assertTrue(offer._validate_checkout())
