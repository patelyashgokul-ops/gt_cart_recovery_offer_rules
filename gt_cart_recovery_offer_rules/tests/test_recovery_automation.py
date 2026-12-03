"""Phase 4 integration tests; external SMTP is isolated at transport only."""
from datetime import timedelta
from unittest.mock import patch, MagicMock
from urllib.parse import urlsplit, parse_qs
import re
from lxml import html

from freezegun import freeze_time
from odoo import fields
from odoo.exceptions import AccessError, ValidationError, UserError
from .common import RecoveryCase, OFFER
from .test_redemption import TestRedemption
from ..models.recovery_mail import RecoveryMail, mail_internal, MAIL_CAPABILITY, HANDOFF_KEY

REMINDER = 'gt.cart.recovery.reminder'
AUTOMATION = 'gt.cart.recovery.automation'


class TestRecoveryAutomation(RecoveryCase):
    transaction = TestRedemption.transaction
    set_transaction_state = TestRedemption.set_transaction_state

    def setUp(self):
        super().setUp()
        self.customer.email = 'recovery@example.test'
        self.product.standard_price = 150
        self.company.email = 'store@example.test'
        self.website.domain = 'https://recovery.example.test'
        self.rule.write({'maximum_discount_percent': 15, 'second_reminder_enabled': True})
        with freeze_time(fields.Datetime.now() - timedelta(hours=4)):
            self.website.write({'gt_recovery_automation_enabled': True, 'gt_recovery_email_enabled': True})
        self.env['gt.cart.recovery.consent'].create({
            'website_id': self.website.id, 'company_id': self.company.id,
            'partner_id': self.customer.id, 'email': self.customer.email,
            'allowed': True, 'evidence': 'Isolated test explicit permission'})

    def cart(self):
        cart = self.make_cart(self.line(price=200))
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at=%s WHERE id=%s',
                            [fields.Datetime.now() - timedelta(hours=3), cart.id])
        cart.invalidate_recordset()
        return cart

    def reminder(self, cart=None):
        cart = cart or self.cart()
        result = self.env['gt.cart.recovery.service']._generate(cart)
        offer = self.env[OFFER].browse(result.get('offer_id'))
        return self.env[REMINDER]._schedule(cart, result=result, offer=offer)

    def deliver(self, reminder, fail_connection=False, transport_error=None, finalize=True):
        mail = mail_internal(reminder.mail_id)
        self.assertTrue(mail._recovery_claim())
        transport = MagicMock()
        with patch.object(type(self.env['ir.mail_server']), '_disable_send', return_value=False), \
             patch.object(type(self.env['ir.mail_server']), '_connect__', side_effect=ConnectionRefusedError() if fail_connection else None, return_value=transport), \
             patch.object(type(self.env['ir.mail_server']), 'send_email', side_effect=transport_error, return_value='<isolated@example.test>'):
            super(RecoveryMail, mail.with_context(**{HANDOFF_KEY: MAIL_CAPABILITY})).send()
        if finalize and mail.exists():
            mail._recovery_finalize()
        return mail

    def test_detection_generation_and_idempotence(self):
        cart = self.cart()
        self.env[AUTOMATION]._cron_detect()
        reminder = self.env[REMINDER].search([('sale_order_id', '=', cart.id)])
        self.assertEqual(len(reminder), 1)
        self.assertEqual(reminder.offer_id.approved_discount, 12.5)
        self.assertEqual(reminder.offer_id.estimated_final_revenue, 187.5)
        self.assertEqual(reminder.offer_id.estimated_final_profit, 37.5)
        self.env[AUTOMATION]._cron_detect()
        self.assertEqual(len(self.env[REMINDER].search([('sale_order_id', '=', cart.id)])), 1)

    def test_recent_disabled_and_historical_carts(self):
        cart = self.make_cart(self.line(price=200))
        self.env[AUTOMATION]._cron_detect()
        self.assertFalse(self.env[REMINDER].search([('sale_order_id', '=', cart.id)]))
        old = self.cart()
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at=%s WHERE id=%s', [self.website.gt_recovery_activated_at - timedelta(seconds=1), old.id])
        old.invalidate_recordset()
        self.env[AUTOMATION]._cron_detect()
        self.assertFalse(self.env[REMINDER].search([('sale_order_id', '=', old.id)]))
        self.website.gt_recovery_automation_enabled = False
        disabled = self.cart()
        self.env[AUTOMATION]._cron_detect()
        self.assertFalse(self.env[REMINDER].search([('sale_order_id', '=', disabled.id)]))

    def test_disabled_rule(self):
        self.rule.active = False
        cart = self.cart()
        self.env[AUTOMATION]._cron_detect()
        self.assertFalse(self.env[REMINDER].search([('sale_order_id', '=', cart.id)]))

    def test_scan_failure_isolation_and_visible_programming_errors(self):
        bad, good = self.cart(), self.cart()
        service = self.env['gt.cart.recovery.service']
        original = type(service)._generate
        def generated(current, order):
            if order.id == bad.id:
                raise ValidationError('Isolated business validation failure')
            return original(current, order)
        with patch.object(type(service), '_generate', autospec=True, side_effect=generated):
            self.env[AUTOMATION]._cron_detect()
        self.assertFalse(self.env[REMINDER].search([('sale_order_id', '=', bad.id)]))
        self.assertTrue(self.env[REMINDER].search([('sale_order_id', '=', good.id)]))
        self.assertTrue(self.env['gt.cart.recovery.event'].search([
            ('sale_order_id', '=', bad.id), ('reason_code', '=', 'TECHNICAL_PROCESSING_FAILURE')]))
        self.cart()
        with patch.object(type(service), '_generate', side_effect=RuntimeError('Isolated programming error')):
            with self.assertRaises(RuntimeError):
                self.env[AUTOMATION]._cron_detect()

    def test_batch_progress(self):
        carts = [self.cart() for _ in range(3)]
        # Restrict unrelated fixture websites without changing native settings.
        self.env['sale.order'].search([('id', 'not in', [c.id for c in carts])]).filtered(lambda o: o.website_id == self.website)
        for _ in range(4):
            self.env[AUTOMATION]._cron_detect(limit=1)
        self.assertTrue(all(self.env[REMINDER].search([('sale_order_id', '=', c.id)]) for c in carts))
        with self.assertRaises(ValueError):
            self.env[AUTOMATION]._cron_detect(limit=1000)

    def test_render_actual_discount_expiry_domain_and_private_data(self):
        other_user = self.make_user('phase4-template-recipient', 'base.group_portal')
        other = other_user.partner_id
        other.email = 'other@example.test'
        self.env.ref('gt_cart_recovery_offer_rules.mail_recovery_first').write({
            'partner_to': str(other.id), 'partner_cc': str(other.id), 'email_cc': other.email})
        reminder = self.reminder()
        reminder.action_queue()
        mail = reminder.mail_id
        self.assertEqual(reminder.state, 'queued')
        self.assertFalse(reminder.sent_at)
        self.assertIn('12.50', mail.body_html)
        self.assertIn('UTC', mail.body_html)
        self.assertIn(str(reminder.expires_at.year), mail.body_html)
        self.assertIn(reminder.expires_at.strftime('%Y-%m-%d %H:%M:%S'), mail.body_html)
        self.assertIn('https://recovery.example.test/shop/cart/recovery/', mail.body_html)
        self.assertNotIn('150.00', mail.body_html)
        self.assertNotIn('margin', html.fromstring(mail.body_html).text_content().lower())
        self.assertEqual(mail.email_to, self.customer.email)
        self.assertFalse(mail.recipient_ids or mail.recipient_cc_ids or mail.email_cc)
        self.assertFalse(mail.mail_message_id.partner_ids or mail.mail_message_id.partner_cc_ids)
        with self.assertRaises(AccessError):
            mail.mail_message_id.with_user(other_user).read(['body'])
        self.assertIn(self.company.email, mail.email_from)
        self.assertFalse(mail.model)
        self.assertFalse(mail.res_id)
        mail_id = mail.id
        reminder.action_queue()
        self.assertEqual(reminder.mail_id.id, mail_id)
        self.assertEqual(self.reminder(reminder.sale_order_id), reminder)

    def test_native_send_success_before_auto_delete(self):
        reminder = self.reminder()
        reminder._queue()
        mail = self.deliver(reminder)
        self.assertEqual(reminder.state, 'sent')
        self.assertTrue(reminder.sent_at)
        self.assertEqual(reminder.attempt_count, 1)
        self.assertFalse(mail.exists())
        self.assertFalse(reminder.mail_id)
        self.assertTrue(reminder.event_ids.filtered(lambda e: e.reason_code == 'FIRST_SENT'))

    def test_persisted_native_outcome_reconciled_after_interruption(self):
        reminder = self.reminder()
        reminder._queue()
        mail = self.deliver(reminder, finalize=False)
        self.assertEqual(mail.state, 'sent')
        self.assertTrue(mail.exists())
        self.assertEqual(reminder.state, 'delivery_uncertain')
        self.assertFalse(reminder.sent_at)
        native_time = mail.gt_recovery_processed_at
        self.assertTrue(native_time)
        with freeze_time(native_time + timedelta(minutes=10)):
            self.env[AUTOMATION]._cron_reminders()
        self.assertEqual(reminder.state, 'sent')
        self.assertEqual(reminder.sent_at, native_time)
        self.assertFalse(mail.exists())
        self.assertEqual(reminder.attempt_count, 1)

    def test_second_timing_original_incentive_and_links(self):
        first = self.reminder()
        first._queue()
        first_body = first.mail_id.body_html
        raw = re.search(r'/shop/cart/recovery/([A-Za-z0-9_-]{43})\?', first_body).group(1)
        token = first.sale_order_id.access_token
        self.deliver(first)
        self.assertTrue(first.offer_id._apply_redemption())
        tx = self.transaction(first.sale_order_id)
        first.sale_order_id.write({'state': 'sent'})
        second = self.env[REMINDER]._schedule(first.sale_order_id, first=first)
        self.assertTrue(second)
        self.assertEqual(second._eligibility(), 'DEFER_PAYMENT')
        self.set_transaction_state(tx, 'error')
        tx._recovery_sync()
        first.sale_order_id.write({'state': 'draft'})
        self.assertEqual(second.scheduled_at, first.sent_at + timedelta(hours=24))
        self.assertEqual(second.expires_at, first.expires_at)
        self.assertEqual(second.offer_id, first.offer_id)
        second._queue()
        self.assertFalse(second.mail_id)
        with freeze_time(second.scheduled_at + timedelta(seconds=1)):
            second._queue()
            self.assertEqual(second.state, 'queued')
            self.assertEqual(second.offer_id.approved_discount, 12.5)
            self.assertEqual(first.offer_id._authorize_credential(raw, self.website, self.website.user_id, token), first.offer_id)
            self.assertEqual(self.env[REMINDER]._schedule(first.sale_order_id, first=first), second)

    def test_second_requires_sent_and_snapshot_enable(self):
        first = self.reminder()
        self.assertFalse(self.env[REMINDER]._schedule(first.sale_order_id, first=first))
        first._queue()
        self.assertFalse(self.env[REMINDER]._schedule(first.sale_order_id, first=first))
        self.deliver(first)
        first._update({'rule_snapshot': dict(first.rule_snapshot, second_reminder_enabled=False)})
        self.assertFalse(self.env[REMINDER]._schedule(first.sale_order_id, first=first))

    def test_second_due_at_expiry_suppressed(self):
        first = self.reminder()
        first._queue()
        with freeze_time(first.expires_at - timedelta(hours=12)):
            self.deliver(first)
        second = self.env[REMINDER]._schedule(first.sale_order_id, first=first)
        self.assertEqual(second.state, 'suppressed')
        self.assertEqual(second.suppression_reason, 'SECOND_DUE_AFTER_EXPIRY')

    def test_purchase_before_queue_without_redemption(self):
        reminder = self.reminder()
        with patch.object(type(reminder.sale_order_id), '_send_order_confirmation_mail'):
            reminder.sale_order_id.action_confirm()
        self.assertEqual(reminder.state, 'suppressed')
        self.assertEqual(reminder.offer_id.state, 'cancelled')
        self.assertFalse(reminder.offer_id.redeemed_at)
        reminder._queue()
        self.assertFalse(reminder.mail_id)

    def test_purchase_after_queue_cancels_only_linked_mail(self):
        reminder = self.reminder()
        reminder._queue()
        unrelated = self.env['mail.mail'].create({'subject': 'Unrelated', 'email_to': 'safe@example.test', 'body_html': '<p>Unrelated</p>'})
        linked = reminder.mail_id
        with patch.object(type(reminder.sale_order_id), '_send_order_confirmation_mail'):
            reminder.sale_order_id.action_confirm()
        self.assertFalse(linked.exists())
        self.assertEqual(unrelated.state, 'outgoing')
        self.assertEqual(reminder.state, 'suppressed')

    def test_purchase_stops_second_and_unrelated_purchase_does_not(self):
        first = self.reminder()
        first._queue()
        self.deliver(first)
        second = self.env[REMINDER]._schedule(first.sale_order_id, first=first)
        other = self.make_cart(self.line())
        with patch.object(type(other), '_send_order_confirmation_mail'):
            other.action_confirm()
        self.assertEqual(second.state, 'pending')
        with patch.object(type(other), '_send_order_confirmation_mail'):
            first.sale_order_id.action_confirm()
        self.assertEqual(second.state, 'suppressed')
        another = self.reminder()
        another._queue()
        self.deliver(another)
        with patch.object(type(other), '_send_order_confirmation_mail'):
            another.sale_order_id.action_confirm()
        self.assertFalse(self.env[REMINDER]._schedule(another.sale_order_id, first=another))

    def test_send_time_expiry_suppression(self):
        reminder = self.reminder()
        reminder._queue()
        mail = mail_internal(reminder.mail_id)
        with freeze_time(reminder.expires_at):
            self.assertFalse(mail._recovery_claim())
        self.assertEqual(reminder.state, 'suppressed')
        self.assertFalse(mail.exists())
        pending = self.reminder()
        with freeze_time(pending.expires_at):
            pending._queue()
        self.assertEqual(pending.state, 'suppressed')
        self.assertFalse(pending.mail_id)

    def test_send_time_optout_and_changed_recipient(self):
        for change in ('optout', 'email'):
            reminder = self.reminder()
            reminder._queue()
            mail = mail_internal(reminder.mail_id)
            if change == 'optout':
                blacklist = self.env['mail.blacklist'].create({'email': self.customer.email})
            else:
                self.customer.email = 'changed@example.test'
            self.assertFalse(mail._recovery_claim())
            self.assertEqual(reminder.state, 'suppressed')
            if change == 'optout':
                blacklist.unlink()

    def test_send_time_financial_and_cart_change(self):
        for change in ('cost', 'cart'):
            reminder = self.reminder()
            reminder._queue()
            if change == 'cost':
                self.product.standard_price = 154  # still eligible for 7.50, below the issued 12.50
            else:
                reminder.sale_order_id.order_line.product_uom_qty = 2
            self.assertEqual(reminder.offer_id._reminder_suppression(), 'suppressed')
            self.assertFalse(mail_internal(reminder.mail_id)._recovery_claim())
            self.assertEqual(reminder.state, 'suppressed')
            self.product.standard_price = 150

    def test_expiration_revocation_and_reward_cleanup(self):
        reminder = self.reminder()
        offer = reminder.offer_id
        raw = offer._issue_redemption_token()
        self.assertTrue(offer._apply_redemption())
        original = offer.original_order_id.amount_total
        offer._internal_update({'automation_check_at': fields.Datetime.to_datetime('2000-01-01')})
        with freeze_time(offer.expires_at):
            self.env[AUTOMATION]._cron_expire()
        self.assertEqual(offer.state, 'expired')
        self.assertTrue(offer.token_revoked_at)
        self.assertFalse(offer._credential_digest())
        self.assertFalse(offer.original_order_id._recovery_managed_lines())
        self.assertGreater(offer.original_order_id.amount_total, original)
        self.assertTrue(offer.managed_coupon_id.exists())
        self.assertFalse(offer.managed_coupon_id.program_id.active)

    def test_no_discount_valid_and_uniqueness(self):
        self.rule.write({'maximum_discount_percent': 0, 'no_discount_reminder_enabled': True})
        reminder = self.reminder()
        order = reminder.sale_order_id
        total = order.amount_total
        reminder._queue()
        self.assertEqual(reminder.communication_mode, 'no_discount')
        self.assertFalse(reminder.offer_id)
        self.assertFalse(order.applied_coupon_ids)
        self.assertEqual(order.amount_total, total)
        self.assertIn('/shop/cart?id=', reminder.mail_id.body_html)
        self.assertEqual(self.reminder(order), reminder)
        self.deliver(reminder)
        tx = self.transaction(order)
        order.write({'state': 'sent'})
        second = self.env[REMINDER]._schedule(order, first=reminder)
        self.assertEqual(second.communication_mode, 'no_discount')
        self.assertEqual(second._eligibility(), 'DEFER_PAYMENT')
        self.set_transaction_state(tx, 'error')
        order.write({'state': 'draft'})
        other_site = self.make_website(self.company)
        with self.assertRaises(ValidationError):
            self.rule.website_id = other_site
        with self.assertRaises(ValidationError):
            order.website_id = other_site

    def test_no_discount_rejects_critical_validation(self):
        self.rule.write({'maximum_discount_percent': 0, 'no_discount_reminder_enabled': True})
        for cost in (0, -1, 170):
            self.product.standard_price = cost
            self.assertFalse(self.reminder())
        self.product.standard_price = 150
        self.rule.no_discount_reminder_enabled = False
        self.assertFalse(self.reminder())

    def test_native_ownership_and_prior_contact(self):
        reminder = self.reminder()
        order = reminder.sale_order_id
        with self.assertRaises(ValidationError):
            order.action_recovery_email_send()
        with patch.object(type(self.env['mail.template']), 'send_mail_batch') as mocked:
            order._cart_recovery_email_send()
            mocked.assert_not_called()
        self.assertFalse(order.cart_recovery_email_sent)
        native = self.env.ref('website_sale.mail_template_sale_cart_recovery')
        with self.assertRaises(ValidationError):
            native.send_mail(order.id)
        order.cart_recovery_email_sent = True
        reminder._queue()
        self.assertEqual(reminder.suppression_reason, 'NATIVE_PRIOR_CONTACT')

    def test_unmanaged_native_manual_action_preserved(self):
        self.website.gt_recovery_automation_enabled = False
        order = self.cart()
        action = order.action_recovery_email_send()
        self.assertEqual(action['res_model'], 'mail.compose.message')

    def test_already_open_native_mass_composer_and_internal_model_blocked(self):
        order = self.cart()
        native = self.env.ref('website_sale.mail_template_sale_cart_recovery')
        wizard = self.env['mail.compose.message'].with_context(website_sale_send_recovery_email=True).create({
            'composition_mode': 'mass_mail', 'model': 'sale.order', 'res_ids': repr(order.ids),
            'template_id': native.id, 'force_send': False})
        with self.assertRaises(ValidationError):
            wizard._action_send_mail()
        with self.assertRaises(ValidationError):
            order.with_context(website_sale_send_recovery_email=True)._message_mail_after_hook(self.env['mail.mail'])
        reminder = self.reminder(order)
        internal = self.env['mail.compose.message'].create({
            'composition_mode': 'mass_mail', 'model': REMINDER, 'res_ids': repr(reminder.ids)})
        with self.assertRaises(AccessError):
            internal._prepare_mail_values(reminder.ids)

    def test_disable_and_reenable_cancels_stale_mail(self):
        reminder = self.reminder()
        reminder._queue()
        mail = reminder.mail_id
        self.website.gt_recovery_email_enabled = False
        self.assertFalse(mail.exists())
        self.assertEqual(reminder.state, 'suppressed')
        self.website.gt_recovery_email_enabled = True
        self.assertGreater(self.website.gt_recovery_email_activated_at, reminder.sale_order_id.gt_recovery_activity_at)
        reminder._queue()
        self.assertFalse(reminder.mail_id)

    def test_safe_connection_failure_and_same_payload_retry(self):
        reminder = self.reminder()
        reminder._queue()
        mail = reminder.mail_id
        body = mail.body_html
        self.deliver(reminder, fail_connection=True)
        self.assertEqual(reminder.state, 'failed')
        self.assertEqual(reminder.next_retry_at, reminder.failed_at + timedelta(minutes=15))
        with freeze_time(reminder.next_retry_at):
            reminder.action_retry()
            self.assertEqual(reminder.mail_id, mail)
            self.assertEqual(mail.body_html, body)
            self.deliver(reminder)
        self.assertEqual(reminder.state, 'sent')
        self.assertEqual(reminder.attempt_count, 2)

    def test_retry_exhaustion(self):
        reminder = self.reminder()
        reminder._queue()
        for attempt, delay in enumerate((15, 60, 240, None), 1):
            self.deliver(reminder, fail_connection=True)
            self.assertEqual(reminder.attempt_count, attempt)
            if delay:
                self.assertEqual(reminder.next_retry_at, reminder.failed_at + timedelta(minutes=delay))
                with freeze_time(reminder.next_retry_at):
                    reminder._retry()
        self.assertTrue(reminder.retry_exhausted)
        self.assertFalse(reminder.next_retry_at)

    def test_uncertain_transport_not_retried(self):
        reminder = self.reminder()
        reminder._queue()
        self.deliver(reminder, transport_error=RuntimeError('isolated transport ambiguity'))
        self.assertEqual(reminder.state, 'delivery_uncertain')
        self.assertFalse(reminder.next_retry_at)
        reminder.action_retry()
        self.assertEqual(reminder.attempt_count, 1)

    def test_permanent_failure_not_retried(self):
        reminder = self.reminder()
        reminder._queue()
        reminder._update({'attempt_count': 1})
        reminder._outcome(reminder.mail_id, 'mail_email_invalid')
        self.assertEqual(reminder.state, 'failed')
        self.assertFalse(reminder.next_retry_at)
        reminder.action_retry()
        self.assertEqual(reminder.attempt_count, 1)

    def test_missing_mail_never_proves_success(self):
        reminder = self.reminder()
        reminder._queue()
        mail_internal(reminder.mail_id).unlink()
        self.env[AUTOMATION]._cron_reminders()
        self.assertEqual(reminder.state, 'delivery_uncertain')
        self.assertFalse(reminder.sent_at)

    def test_consent_required_and_revocation(self):
        consent = self.env['gt.cart.recovery.consent'].search([('website_id', '=', self.website.id)])
        consent.allowed = False
        reminder = self.reminder()
        reminder._queue()
        self.assertEqual(reminder.suppression_reason, 'COMMUNICATION_NOT_PERMITTED')
        consent.allowed = True
        next_reminder = self.reminder()
        next_reminder._queue()
        consent.allowed = False
        self.assertEqual(next_reminder.state, 'suppressed')
        self.assertFalse(next_reminder.mail_id)

    def test_optout_token_scope(self):
        reminder = self.reminder()
        reminder._queue()
        token = re.search(r'/stop/([A-Za-z0-9_-]{43})', reminder.mail_id.body_html).group(1)
        other = self.make_website(self.company)
        consent = self.env['gt.cart.recovery.consent']
        self.assertFalse(consent._stop_from_token(token, other))
        self.assertTrue(consent._stop_from_token(token, self.website))
        self.assertEqual(reminder.state, 'suppressed')

    def test_protected_actions_and_mail_mutations(self):
        for name, value in (('gt_recovery_activated_at', '2000-01-01'), ('gt_recovery_email_enabled', True)):
            with self.assertRaises(AccessError):
                self.env['website'].with_context(**{'default_' + name: value}).create({
                    'name': 'Forbidden activation defaults', 'company_id': self.company.id})
        reminder = self.reminder()
        for action in ('action_queue', 'action_retry', 'action_cancel'):
            with self.assertRaises(AccessError):
                getattr(reminder.with_user(self.reader), action)()
        with self.assertRaises(AccessError):
            self.env[REMINDER].create({})
        with self.assertRaises(AccessError):
            reminder.write({'state': 'sent'})
        reminder._queue()
        with self.assertRaises(AccessError):
            reminder.mail_id.write({'state': 'sent'})
        with self.assertRaises(AccessError):
            reminder.mail_id.unlink()
        with self.assertRaises(UserError):
            reminder.mail_id.send()
        unrelated = self.env['mail.mail'].create({'subject': 'Unrelated manual batch', 'email_to': 'unrelated@example.test'})
        with patch.object(type(self.env['ir.mail_server']), '_connect__') as connection:
            with self.assertRaises(UserError):
                (unrelated | reminder.mail_id).send()
            connection.assert_not_called()
        self.assertEqual(unrelated.state, 'outgoing')
        with self.assertRaises(AccessError):
            self.env['mail.mail'].create({'gt_recovery_reminder_id': reminder.id})

    def test_public_portal_and_cross_company_access(self):
        reminder = self.reminder()
        portal = self.make_user('phase4-portal', 'base.group_portal')
        for user in (portal, self.website.user_id):
            with self.assertRaises(AccessError):
                reminder.with_user(user).read(['state'])
        company = self.make_company()
        manager = self.make_user('phase4-other-manager', 'gt_cart_recovery_offer_rules.group_recovery_manager', company=company)
        with self.assertRaises(AccessError):
            reminder.with_user(manager).read(['state'])

    def test_audit_does_not_contain_credentials(self):
        reminder = self.reminder()
        reminder._queue()
        raw = re.search(r'/recovery/([A-Za-z0-9_-]{43})\?', reminder.mail_id.body_html).group(1)
        events = reminder.event_ids.read(['reason_code', 'message'])
        self.assertNotIn(raw, str(events))
        self.assertNotIn('https://', str(events))

    def test_cron_templates_and_views_registered(self):
        for suffix, interval in (('detect', 15), ('reminders', 5), ('expire', 15)):
            cron = self.env.ref('gt_cart_recovery_offer_rules.cron_recovery_' + suffix)
            self.assertEqual(cron.interval_number, interval)
            self.assertEqual(cron.interval_type, 'minutes')
        for user in (self.reader, self.manager):
            self.env[REMINDER].with_user(user).get_views([(False, 'list'), (False, 'form'), (False, 'search')])

    def test_payment_pending_deferred_then_failure_resumes_same_reminder(self):
        reminder = self.reminder()
        offer = reminder.offer_id
        self.assertTrue(offer._apply_redemption())
        tx = self.transaction(reminder.sale_order_id)
        reminder.sale_order_id.write({'state': 'sent'})
        reminder._queue()
        self.assertEqual(reminder.state, 'pending')
        self.assertFalse(reminder.mail_id)
        self.assertEqual(reminder._eligibility(), 'DEFER_PAYMENT')
        self.set_transaction_state(tx, 'error')
        tx._recovery_sync()
        reminder.sale_order_id.write({'state': 'draft'})
        with freeze_time(reminder.scheduled_at):
            reminder._queue()
        self.assertEqual(reminder.state, 'queued')
        self.assertEqual(self.reminder(reminder.sale_order_id), reminder)

    def test_expiry_preserves_payment_and_late_completion(self):
        reminder = self.reminder()
        reminder._queue()
        offer = reminder.offer_id
        self.assertTrue(offer._apply_redemption())
        order = reminder.sale_order_id
        tx = self.transaction(order)
        offer._internal_update({'automation_check_at': fields.Datetime.to_datetime('2000-01-01')})
        with freeze_time(offer.expires_at + timedelta(minutes=1)):
            self.env[AUTOMATION]._cron_expire()
            self.assertEqual(offer.state, 'active')
            self.assertEqual(order.amount_total, 187.5)
            self.assertTrue(order._recovery_managed_lines())
            self.assertTrue(offer.token_revoked_at)
            self.assertEqual(reminder.state, 'suppressed')
            self.set_transaction_state(tx, 'authorized')
            self.assertTrue(tx._recovery_sync())
            with patch.object(type(order), '_send_order_confirmation_mail'):
                tx._check_amount_and_confirm_order()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'redeemed')
        self.assertEqual(order.amount_total, 187.5)
        self.assertTrue(offer.managed_coupon_id.exists())

    def test_retry_optout_purchase_and_expiry(self):
        for change in ('expiry', 'purchase', 'optout'):
            reminder = self.reminder()
            reminder._queue()
            self.deliver(reminder, fail_connection=True)
            if change == 'expiry':
                when = reminder.expires_at
            else:
                when = reminder.next_retry_at
            if change == 'purchase':
                with patch.object(type(reminder.sale_order_id), '_send_order_confirmation_mail'):
                    reminder.sale_order_id.action_confirm()
            elif change == 'optout':
                self.env['mail.blacklist'].create({'email': self.customer.email})
            with freeze_time(when):
                reminder.action_retry()
            self.assertEqual(reminder.state, 'suppressed')
            self.assertEqual(reminder.attempt_count, 1)

    def test_claim_idempotence_and_revoked_credential(self):
        reminder = self.reminder()
        reminder._queue()
        mail = mail_internal(reminder.mail_id)
        self.assertTrue(mail._recovery_claim())
        self.assertFalse(mail._recovery_claim())
        self.assertEqual(reminder.attempt_count, 1)
        other = self.reminder()
        other._queue()
        other.offer_id.action_revoke_credential()
        self.assertFalse(mail_internal(other.mail_id)._recovery_claim())
        self.assertEqual(other.state, 'suppressed')

    def test_no_third_reminder_and_native_transition_ownership(self):
        first = self.reminder()
        first._queue()
        self.deliver(first)
        second = self.env[REMINDER]._schedule(first.sale_order_id, first=first)
        with freeze_time(second.scheduled_at):
            second._queue()
            self.deliver(second)
        self.assertEqual(self.env[REMINDER]._schedule(first.sale_order_id, first=second), second)
        self.assertEqual(self.env[REMINDER].search_count([('sale_order_id', '=', first.sale_order_id.id)]), 2)
        self.website.gt_recovery_automation_enabled = False
        with self.assertRaises(ValidationError):
            first.sale_order_id.action_recovery_email_send()
        self.assertFalse(first.sale_order_id.cart_recovery_email_sent)

    def test_database_uniqueness_covers_both_modes(self):
        from psycopg2.errors import UniqueViolation
        from ..models.recovery_reminder import RecoveryReminder
        for no_discount in (False, True):
            if no_discount:
                self.rule.write({'maximum_discount_percent': 0, 'no_discount_reminder_enabled': True})
            reminder = self.reminder()
            values = {name: reminder[name].id if reminder._fields[name].type == 'many2one' else reminder[name]
                      for name in ('company_id', 'website_id', 'sale_order_id', 'customer_id', 'rule_id',
                                   'abandonment_episode_key', 'reminder_type', 'communication_mode',
                                   'scheduled_at', 'expires_at', 'offer_id')}
            with self.assertRaises(UniqueViolation), self.env.cr.savepoint():
                super(RecoveryReminder, self.env[REMINDER]).create(values)

    def test_three_websites_two_companies_render_isolation(self):
        company_b = self.make_company('Phase 4 Company B')
        company_b.currency_id = self.make_currency(code='X4B')
        company_b.email = 'store-b@example.test'
        sites = [self.website, self.make_website(self.company), self.make_website(company_b)]
        self.env.user.company_ids |= company_b
        for index, website in enumerate(sites):
            website.name = ('Phase 4 Store A1', 'Phase 4 Store A2', 'Phase 4 Store B1')[index]
            website.domain = 'https://store-%s.example.test' % index
            if website != self.website:
                with freeze_time(fields.Datetime.now() - timedelta(hours=4)):
                    website.write({'gt_recovery_automation_enabled': True, 'gt_recovery_email_enabled': True})
                self.make_rule(website, active=True, maximum_discount_percent=2 + index)
                self.product.with_company(website.company_id).standard_price = 150
            recipient = self.env['res.partner'].create({'name': 'Phase 4 Recipient %s' % index,
                                                        'email': 'phase4-recipient%s@example.test' % index})
            self.env['gt.cart.recovery.consent'].with_company(website.company_id).create({
                'website_id': website.id, 'company_id': website.company_id.id, 'partner_id': recipient.id,
                'email': recipient.email, 'allowed': True, 'evidence': 'Explicit isolated website permission'})
            order = self.make_cart(self.line(price=200), website=website, partner_id=recipient.id)
            self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at=%s WHERE id=%s', [fields.Datetime.now() - timedelta(hours=3), order.id])
            order.invalidate_recordset()
            scoped = self.env['gt.cart.recovery.service'].with_company(website.company_id)
            result = scoped._generate(order)
            offer = self.env[OFFER].browse(result['offer_id'])
            self.assertEqual(offer.approved_discount, (12.5, 6, 8)[index])
            reminder = self.env[REMINDER].with_company(website.company_id)._schedule(order, offer=offer)
            reminder._queue()
            mail = reminder.mail_id
            self.assertIn(website.domain + '/shop/cart/recovery/', mail.body_html)
            self.assertIn(website.name, mail.body_html)
            self.assertIn(recipient.name, mail.body_html)
            self.assertEqual(mail.email_to, recipient.email)
            self.assertIn(('%0.2f' % offer.approved_discount), mail.body_html)
            self.assertIn(website.company_id.email, mail.email_from)
            self.assertIn(order.currency_id.symbol, mail.body_html)
            self.assertEqual(mail.record_alias_domain_id, website.company_id.alias_domain_id)
            self.assertEqual(reminder.company_id, website.company_id)
            self.assertEqual(reminder.rule_id.website_id, website)

    def test_native_scheduled_path_isolation(self):
        # Real native cron, including computed Domain/custom SQL. Disable unrelated
        # fixture follow-ups in this rollback-only test to isolate candidate selection.
        self.env['website'].search([('send_abandoned_cart_followup', '=', True)]).write({'send_abandoned_cart_followup': False})
        unmanaged = self.make_website(self.company, enabled=False)
        with freeze_time(fields.Datetime.now() - timedelta(hours=4)):
            self.website.write({'send_abandoned_cart_followup': True, 'cart_abandoned_delay': 1})
            unmanaged.write({'send_abandoned_cart_followup': True, 'cart_abandoned_delay': 1})
            self.env.flush_all()
        managed_order = self.cart()
        unmanaged_order = self.make_cart(self.line(), website=unmanaged)
        before = fields.Datetime.now() - timedelta(hours=2)
        (managed_order | unmanaged_order).write({'date_order': before})
        with patch.object(type(self.env['ir.cron']), '_commit_progress', return_value=100):
            self.env['website']._cron_send_abandoned_cart_email()
        self.assertFalse(managed_order.cart_recovery_email_sent)
        self.assertTrue(unmanaged_order.cart_recovery_email_sent)
        self.assertTrue(self.env['mail.mail'].search([('model', '=', 'sale.order'), ('res_id', '=', unmanaged_order.id)]))
