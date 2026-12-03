"""Operational communication records. Raw links exist only in the restricted mail payload."""
from uuid import uuid4
import hashlib
from urllib.parse import urlencode, urlsplit

from odoo import api, fields, models, tools
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER
from .margin_engine import _number

STATES = [(s, s.replace('_', ' ').title()) for s in
          ('pending', 'queued', 'sent', 'failed', 'delivery_uncertain', 'cancelled', 'suppressed')]


class RecoveryReminder(models.Model):
    _name = 'gt.cart.recovery.reminder'
    _description = 'Cart Recovery Reminder'
    _rec_name = 'reference'
    _order = 'scheduled_at, id'
    _check_company_auto = True

    reference = fields.Char(required=True, readonly=True, default=lambda self: uuid4().hex)
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    website_id = fields.Many2one('website', required=True, readonly=True, check_company=True)
    offer_id = fields.Many2one('gt.cart.recovery.offer', readonly=True, ondelete='restrict', check_company=True)
    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True, ondelete='restrict', check_company=True, index=True)
    customer_id = fields.Many2one('res.partner', required=True, readonly=True, ondelete='restrict', check_company=True)
    rule_id = fields.Many2one('gt.cart.recovery.rule', required=True, readonly=True, ondelete='restrict', check_company=True)
    abandonment_episode_key = fields.Char(required=True, readonly=True)
    reminder_type = fields.Selection([('first', 'First reminder'), ('second', 'Second reminder')], required=True, readonly=True)
    communication_mode = fields.Selection([('discount', 'Discount offer'), ('no_discount', 'Reminder without discount')], required=True, readonly=True)
    scheduled_at = fields.Datetime(required=True, readonly=True, index=True)
    expires_at = fields.Datetime(required=True, readonly=True, index=True)
    queued_at = fields.Datetime(readonly=True)
    sent_at = fields.Datetime(readonly=True)
    failed_at = fields.Datetime(readonly=True)
    cancelled_at = fields.Datetime(readonly=True)
    handoff_at = fields.Datetime(readonly=True)
    state = fields.Selection(STATES, default='pending', required=True, readonly=True, index=True)
    previous_delivery_state = fields.Selection(STATES, readonly=True)
    work_at = fields.Datetime(default=fields.Datetime.now, readonly=True, index=True)
    attempt_count = fields.Integer(readonly=True)
    next_retry_at = fields.Datetime(readonly=True, index=True)
    retry_exhausted = fields.Boolean(readonly=True)
    mail_id = fields.Many2one('mail.mail', readonly=True, ondelete='set null', groups=MANAGER)
    template_id = fields.Many2one('mail.template', readonly=True, groups=MANAGER)
    recipient_snapshot = fields.Char(readonly=True, groups=MANAGER)
    failure_reason_code = fields.Char(readonly=True)
    failure_summary = fields.Char(readonly=True)
    suppression_reason = fields.Char(readonly=True)
    rule_snapshot = fields.Json(readonly=True, groups=MANAGER)
    cart_fingerprint = fields.Char(readonly=True, groups=MANAGER)
    cart_access_digest = fields.Char(readonly=True, groups=MANAGER)
    event_ids = fields.One2many('gt.cart.recovery.event', 'reminder_id', readonly=True)
    _episode_type_unique = models.Constraint('UNIQUE(sale_order_id, abandonment_episode_key, reminder_type)',
                                             'Only one logical reminder of each type is allowed per cart episode.')
    _mode_offer = models.Constraint("CHECK ((communication_mode = 'discount') = (offer_id IS NOT NULL))",
                                    'Discount reminders require an offer; ordinary reminders cannot have one.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Reminders can only be scheduled by recovery evaluation.')

    def write(self, vals):
        raise AccessError('Reminder evidence is maintained by recovery processing.')

    @api.ondelete(at_uninstall=False)
    def _protect_history(self):
        raise AccessError('Reminder history is retained.')

    def _update(self, vals):
        if 'state' in vals and self and self.state != vals['state']:
            vals = dict(vals, previous_delivery_state=self.state)
        return super(RecoveryReminder, self.sudo()).write(vals)

    def _sync_offer_status(self):
        # Reconcile in a later business transaction. SMTP postprocessing must
        # not update an offer a concurrent purchase may already have closed.
        if self.offer_id:
            prefix = self.reminder_type + '_reminder'
            self.offer_id._internal_update({prefix + '_status': self.state if self.state in ('queued', 'sent', 'failed') else False,
                                           prefix + '_at': self.sent_at if self.state == 'sent' else False})

    def _actor(self):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError('Only Recovery Managers may operate reminders.')
        self.check_access('read')
        if any(r.company_id not in self.env.companies for r in self):
            raise AccessError('The reminder company is outside the active companies.')
        for reminder in self:
            self.env['gt.cart.recovery.margin.engine']._check_actor(reminder.sale_order_id)

    def _lock(self):
        self.ensure_one()
        self.sale_order_id._recovery_lock_cart()
        if self.offer_id:
            self.offer_id._lock_redemption()
        else:
            self.env.cr.execute('UPDATE sale_order SET gt_recovery_lock_version = gt_recovery_lock_version + 1 WHERE id = %s', [self.sale_order_id.id])
        self.flush_recordset()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_reminder WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()

    def _event(self, code):
        from .recovery_event import RecoveryEvent
        self.env['gt.cart.recovery.exception']._record(self.sale_order_id, code, offer=self.offer_id, reminder=self)
        events = self.env['gt.cart.recovery.event'].sudo()
        if events.search_count([('reminder_id', '=', self.id), ('reason_code', '=', code)], limit=1):
            return
        super(RecoveryEvent, events).create({
            'company_id': self.company_id.id, 'website_id': self.website_id.id,
            'offer_id': self.offer_id.id, 'sale_order_id': self.sale_order_id.id,
            'rule_id': self.rule_id.id, 'reminder_id': self.id,
            'event_type': 'reminder_operation', 'reason_code': code, 'user_id': self.env.uid,
            'delivery_state': self.state,
            'previous_delivery_state': self.previous_delivery_state,
        })

    @api.model
    def _schedule(self, order, result=None, offer=None, first=None):
        self.env['gt.cart.recovery.margin.engine']._check_actor(order)
        order._recovery_lock_cart()
        # The parent write fence makes repeatable-read waiters restart their
        # snapshot before checking the child uniqueness constraint.
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_lock_version = gt_recovery_lock_version + 1 WHERE id=%s', [order.id])
        order.invalidate_recordset()
        episode = order.gt_recovery_episode or 'initial'
        kind = 'second' if first else 'first'
        existing = self.search([('sale_order_id', '=', order.id), ('abandonment_episode_key', '=', episode), ('reminder_type', '=', kind)], limit=1)
        if existing:
            return existing
        if offer and offer.episode_key != episode:
            # A returning shopper may retain an active offer. Its two email
            # credentials/communication sequence must not restart for a new episode.
            return self.browse()
        if first:
            first._lock()
            if (first.reminder_type != 'first' or first.sale_order_id != order
                    or first.abandonment_episode_key != episode or first.state != 'sent'
                    or order.state not in ('draft', 'sent') or (first.offer_id and first.offer_id.state != 'active')
                    or not first.sent_at or not first.rule_snapshot.get('second_reminder_enabled')):
                return self.browse()
            rule, snapshot = first.rule_id, first.rule_snapshot
            offer, expiry = first.offer_id, first.expires_at
            due = fields.Datetime.add(first.sent_at, hours=snapshot['second_reminder_delay_hours'])
        else:
            if offer:
                rule, snapshot, expiry = offer.rule_id, offer.rule_snapshot, offer.expires_at
            elif result and result.get('reminder_eligible'):
                rule = self.env['gt.cart.recovery.rule'].browse(result['rule_id'])
                rule._lock_recovery_configuration()
                snapshot = {name: rule[name] for name in rule._numeric_fields} | {
                    'second_reminder_enabled': rule.second_reminder_enabled,
                    'no_discount_reminder_enabled': rule.no_discount_reminder_enabled}
                expiry = fields.Datetime.add(fields.Datetime.now(), hours=rule.offer_validity_hours)
            else:
                return self.browse()
            due = fields.Datetime.now()
        values = {
            'company_id': order.company_id.id, 'website_id': order.website_id.id,
            'offer_id': offer.id if offer else False, 'sale_order_id': order.id,
            'customer_id': order.partner_id.id, 'rule_id': rule.id,
            'abandonment_episode_key': episode, 'reminder_type': kind,
            'communication_mode': 'discount' if offer else 'no_discount',
            'scheduled_at': due, 'expires_at': expiry, 'rule_snapshot': snapshot,
            'cart_fingerprint': order._recovery_fingerprint(),
            'recipient_snapshot': tools.email_normalize(order.partner_id.email or ''),
        }
        reminder = super(RecoveryReminder, self.sudo().with_context({})).create(values)
        reminder._event(kind.upper() + '_SCHEDULED')
        if due >= expiry:
            reminder._suppress('SECOND_DUE_AFTER_EXPIRY')
        elif order.cart_recovery_email_sent:
            reminder._suppress('NATIVE_PRIOR_CONTACT')
        return reminder

    def _eligibility(self):
        """Shared queue/handoff/retry validation; no independent margin calculation."""
        self.ensure_one()
        order, website = self.sale_order_id, self.website_id
        now = fields.Datetime.now()
        if not (website.gt_cart_recovery_enabled and website.gt_recovery_automation_enabled and website.gt_recovery_email_enabled):
            return 'AUTOMATION_DISABLED'
        if (website.company_id != self.company_id or order.company_id != self.company_id
                or order.website_id != website or order.partner_id != self.customer_id
                or self.rule_id.website_id != website):
            return 'IDENTITY_CHANGED'
        if (not website.gt_recovery_activated_at or order.gt_recovery_activity_at < website.gt_recovery_activated_at
                or not website.gt_recovery_email_activated_at or order.gt_recovery_activity_at < website.gt_recovery_email_activated_at):
            return 'ACTIVATION_CUTOFF'
        if not self.rule_id.active:
            return 'RULE_DISABLED'
        if order.state not in ('draft', 'sent'):
            return 'PURCHASE_OR_CART_CLOSED'
        if now >= self.expires_at:
            return 'EXPIRED'
        if (order.gt_recovery_episode or 'initial') != self.abandonment_episode_key:
            return 'EPISODE_CHANGED'
        if order.cart_recovery_email_sent:
            return 'NATIVE_PRIOR_CONTACT'
        email = tools.email_normalize(self.customer_id.email or '')
        if not email or email != self.recipient_snapshot:
            return 'RECIPIENT_CHANGED'
        consent = self.env['gt.cart.recovery.consent'].sudo().search([
            ('website_id', '=', website.id), ('company_id', '=', self.company_id.id),
            ('partner_id', '=', self.customer_id.id), ('email', '=', email), ('allowed', '=', True)], limit=1)
        if not consent or self.env['mail.blacklist'].sudo().search_count([('email', '=', email)], limit=1):
            return 'COMMUNICATION_NOT_PERMITTED'
        if order._recovery_fingerprint() != self.cart_fingerprint:
            return 'CART_CHANGED'
        if self.offer_id and self.offer_id._protected_reservation():
            return 'DEFER_PAYMENT'
        service = self.env['gt.cart.recovery.service'].sudo().with_company(self.company_id)
        if service._payment_states(order.sudo()) & {'draft', 'pending', 'authorized'}:
            return 'DEFER_PAYMENT'
        result = service._evaluate(order.sudo(), prior_offer=self.offer_id.sudo() if self.offer_id else None)
        if result['reason_code'] in ('PAYMENT_IN_PROGRESS', 'PAYMENT_STATUS_UNKNOWN'):
            return 'DEFER_PAYMENT'
        if self.offer_id:
            offer = self.offer_id
            if (offer.state != 'active' or offer.expires_at <= now or offer.token_revoked_at
                    or offer.original_order_id != order or offer.customer_id != self.customer_id
                    or not result['eligible'] or result['approved_discount'] < offer.approved_discount):
                return 'OFFER_NO_LONGER_SAFE'
        elif not (result.get('reminder_eligible') and result['rule_id'] == self.rule_id.id
                  and self.rule_snapshot.get('no_discount_reminder_enabled')
                  and _number(result.get('original_margin_percent', -1)) >= _number(self.rule_snapshot['minimum_margin_percent'])):
            return 'NO_DISCOUNT_NOT_ELIGIBLE'
        if self.reminder_type == 'second':
            first = self.search([('sale_order_id', '=', order.id), ('abandonment_episode_key', '=', self.abandonment_episode_key), ('reminder_type', '=', 'first')], limit=1)
            if first.state != 'sent' or not first.sent_at or first.offer_id != self.offer_id:
                return 'FIRST_NOT_SENT'
        return False

    def _suppress(self, reason, cancelled=False):
        if self.state in ('sent', 'delivery_uncertain', 'cancelled', 'suppressed'):
            return
        mail = self.mail_id.sudo()
        if mail and mail.state in ('outgoing', 'exception'):
            from .recovery_mail import mail_internal
            mail_internal(mail).cancel()
            mail_internal(mail).unlink()
        self._update({'state': 'cancelled' if cancelled else 'suppressed', 'suppression_reason': reason,
                      'cancelled_at': fields.Datetime.now(), 'next_retry_at': False})
        self._sync_offer_status()
        self._event(reason)

    def _purge_expired_payload(self):
        mail = self.mail_id.sudo()
        if mail:
            mail.flush_recordset()
            self.env.cr.execute('SELECT id FROM mail_mail WHERE id=%s FOR UPDATE SKIP LOCKED', [mail.id])
            if not self.env.cr.fetchone():
                self._update({'work_at': fields.Datetime.add(fields.Datetime.now(), minutes=5)})
                return
            from .recovery_mail import mail_internal
            mail_internal(mail).unlink()
        self._update({'work_at': False})
        self._event('EXPIRED_PAYLOAD_PURGED')

    def _queue(self):
        self.ensure_one()
        self._lock()
        if self.state != 'pending' or self.scheduled_at > fields.Datetime.now():
            return
        reason = self._eligibility()
        if reason:
            if reason == 'DEFER_PAYMENT':
                self._update({'scheduled_at': fields.Datetime.add(fields.Datetime.now(), minutes=5)})
                self._event(reason)
            else:
                self._suppress(reason)
            return
        domain = (self.website_id.domain or '').rstrip('/')
        parsed = urlsplit(domain)
        if parsed.scheme not in ('https', 'http') or not parsed.netloc or parsed.username or parsed.query or parsed.fragment or parsed.path:
            self._suppress('TRUSTED_WEBSITE_DOMAIN_REQUIRED')
            return
        sender = tools.email_normalize(self.company_id.email or '')
        if not sender:
            self._suppress('COMPANY_SENDER_REQUIRED')
            return
        token = self.sale_order_id._portal_ensure_token()
        self._update({'cart_access_digest': hashlib.sha256(token.encode()).hexdigest()})
        if self.offer_id:
            raw = self.offer_id._issue_email_token(self.reminder_type)
            path = '/shop/cart/recovery/' + raw
            query = {'access_token': token}
        else:
            path = '/shop/cart'
            query = {'id': self.sale_order_id.id, 'access_token': token}
        url = domain + path + '?' + urlencode(query)
        optout = self.env['gt.cart.recovery.consent']._issue_stop_token(self)
        stop_url = domain + '/shop/cart/recovery/stop/' + optout
        template = self.env.ref('gt_cart_recovery_offer_rules.mail_recovery_' + ('no_discount' if not self.offer_id else self.reminder_type))
        # Primitive rendering values live in memory only. No chatter posting.
        lang = self.customer_id.lang or self.env.lang
        context = dict(self.env.context, lang=lang, recovery_url=url, recovery_stop_url=stop_url,
                       recovery_logo=domain + '/web/image/website/%s/logo' % self.website_id.id if self.website_id.logo else False,
                       recovery_expiry=tools.format_datetime(self.env, self.expires_at, tz='UTC', lang_code=lang,
                                                             dt_format='yyyy-MM-dd HH:mm:ss') + ' UTC',
                       recovery_amount=tools.format_amount(self.env, self.offer_id.approved_discount, self.sale_order_id.currency_id, lang_code=lang) if self.offer_id else '')
        from .recovery_mail import mail_internal
        mail_id = mail_internal(template.with_context(context)).send_mail(self.id, force_send=False, email_values={
            'email_to': self.recipient_snapshot, 'email_from': tools.formataddr((self.website_id.name, sender)),
            'reply_to': sender, 'recipient_ids': [(5, 0, 0)], 'email_cc': False,
            'recipient_cc_ids': [(5, 0, 0)],
            'partner_ids': [(5, 0, 0)], 'partner_cc_ids': [(5, 0, 0)],
            'model': False, 'res_id': False, 'auto_delete': True,
            'record_alias_domain_id': self.company_id.alias_domain_id.id,
            'gt_recovery_reminder_id': self.id,
        })
        self._update({'mail_id': mail_id, 'template_id': template.id, 'state': 'queued', 'queued_at': fields.Datetime.now()})
        self._event(self.reminder_type.upper() + '_QUEUED')

    def _outcome(self, mail, failure_type=None, processed_at=None):
        if self.state not in ('queued', 'delivery_uncertain'):
            return
        now = processed_at or fields.Datetime.now()
        if mail.state == 'sent' and not failure_type:
            self._update({'state': 'sent', 'sent_at': now, 'next_retry_at': False,
                          'failure_reason_code': False, 'failure_summary': False})
            self._event(self.reminder_type.upper() + '_SENT')
        elif failure_type == 'mail_smtp':
            # Native send() uses this category only when _connect__ failed,
            # before any message was submitted to SMTP.
            exhausted = self.attempt_count >= 4
            delays = {1: 15, 2: 60, 3: 240}
            retry = fields.Datetime.add(now, minutes=delays.get(self.attempt_count, 240))
            self._update({'state': 'failed', 'failed_at': now, 'failure_reason_code': 'SMTP_CONNECTION_FAILED',
                          'failure_summary': 'Mail server connection failed before message submission.',
                          'retry_exhausted': exhausted, 'next_retry_at': retry if not exhausted and retry < self.expires_at else False})
            self._event('RETRY_EXHAUSTED' if exhausted else 'RETRY_SCHEDULED_%s' % self.attempt_count)
        elif failure_type in ('mail_email_invalid', 'mail_email_missing', 'mail_from_invalid', 'mail_from_missing', 'mail_bl', 'mail_optout'):
            self._update({'state': 'failed', 'failed_at': now, 'failure_reason_code': 'PERMANENT_ADDRESS_FAILURE',
                          'failure_summary': 'Address or communication configuration requires review.', 'next_retry_at': False})
            self._event('PERMANENT_ADDRESS_FAILURE')
        else:
            self._update({'state': 'delivery_uncertain', 'failed_at': now, 'failure_reason_code': 'OUTCOME_UNCERTAIN',
                          'failure_summary': 'External acceptance cannot be established. Review before further contact.', 'next_retry_at': False})
            self._event('OUTCOME_UNCERTAIN')

    def _retry(self):
        self._lock()
        if self.state != 'failed' or self.failure_reason_code != 'SMTP_CONNECTION_FAILED' or self.attempt_count >= 4:
            return
        if not self.next_retry_at or self.next_retry_at > fields.Datetime.now():
            return
        reason = self._eligibility()
        if reason:
            if reason == 'DEFER_PAYMENT':
                self._update({'next_retry_at': fields.Datetime.add(fields.Datetime.now(), minutes=5)})
            else:
                self._suppress(reason)
            return
        if not self.mail_id:
            self._update({'state': 'delivery_uncertain', 'next_retry_at': False, 'failure_reason_code': 'MISSING_MAIL'})
            self._event('MISSING_MAIL')
            return
        from .recovery_mail import mail_internal
        mail_internal(self.mail_id.sudo()).mark_outgoing()
        self._update({'state': 'queued', 'next_retry_at': False})
        self._event('RETRY_QUEUED_%s' % self.attempt_count)

    def action_queue(self):
        self._actor()
        for reminder in self:
            reminder._queue()
        return False

    def action_retry(self):
        self._actor()
        for reminder in self:
            reminder._retry()
        return False

    def action_cancel(self):
        self._actor()
        for reminder in self:
            reminder._lock()
            reminder._suppress('MANAGER_CANCELLED', cancelled=True)
        return False

    def action_open_cart(self):
        self._actor()
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'sale.order', 'res_id': self.sale_order_id.id, 'view_mode': 'form'}

    def action_open_offer(self):
        self._actor()
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.cart.recovery.offer', 'res_id': self.offer_id.id, 'view_mode': 'form'}


class ReminderEvent(models.Model):
    _inherit = 'gt.cart.recovery.event'

    event_type = fields.Selection(selection_add=[('reminder_operation', 'Reminder operation')], ondelete={'reminder_operation': 'cascade'})
    reminder_id = fields.Many2one('gt.cart.recovery.reminder', readonly=True, ondelete='restrict', index=True)
    delivery_state = fields.Selection(STATES, readonly=True)
    previous_delivery_state = fields.Selection(STATES, readonly=True)
