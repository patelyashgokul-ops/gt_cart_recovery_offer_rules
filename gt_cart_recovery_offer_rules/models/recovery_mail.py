"""Native queue owns SMTP processing; recovery owns safe connection-failure retries.

The claim transaction commits BEFORE native SMTP. A crash after claim leaves an
uncertain outcome and cannot cause automatic resubmission. Business locks never
span network I/O. There is intentionally no exactly-once SMTP delivery claim.
"""
import hashlib
from odoo import api, fields, models, SUPERUSER_ID
from odoo.exceptions import AccessError, UserError

MAIL_KEY = '_gt_recovery_mail_internal'
MAIL_CAPABILITY = object()
HANDOFF_KEY = '_gt_recovery_mail_handoff'


def mail_internal(records):
    return records.with_context(**{MAIL_KEY: MAIL_CAPABILITY})


def authorized(env):
    return env.context.get(MAIL_KEY) is MAIL_CAPABILITY


def dispatch_recovery_mail(registry, mail_id, company_id):
    """Scheduler boundary only. Separate durable claim and native transport txns."""
    context = {'allowed_company_ids': [company_id], MAIL_KEY: MAIL_CAPABILITY}
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, context)
        mail = env['mail.mail'].browse(mail_id).exists()
        if not mail or not mail._recovery_claim():
            cr.commit()
            return
        cr.commit()
    # A failure/rollback here deliberately leaves the durable uncertain claim.
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, dict(context, **{HANDOFF_KEY: MAIL_CAPABILITY}))
        mail = env['mail.mail'].browse(mail_id).exists()
        if mail:
            super(RecoveryMail, mail).send(auto_commit=False, raise_exception=False)
        cr.commit()
    # Native mail evidence is durable first. Reconcile in a fresh snapshot so a
    # purchase committed during SMTP cannot invalidate audit foreign-key inserts.
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, context)
        mail = env['mail.mail'].browse(mail_id).exists()
        if mail:
            mail._recovery_finalize()
        cr.commit()


class RecoveryMail(models.Model):
    _inherit = 'mail.mail'

    gt_recovery_reminder_id = fields.Many2one('gt.cart.recovery.reminder', readonly=True, ondelete='restrict', index=True,
                                              groups='base.group_system')
    gt_recovery_processed_at = fields.Datetime(readonly=True, copy=False, groups='base.group_system')
    _one_mail_per_reminder = models.UniqueIndex('(gt_recovery_reminder_id) WHERE gt_recovery_reminder_id IS NOT NULL')

    @api.model_create_multi
    def create(self, vals_list):
        if not authorized(self.env) and any(v.get('gt_recovery_reminder_id') for v in vals_list):
            raise AccessError('Recovery mail can only be created by reminder processing.')
        return super().create(vals_list)

    def write(self, vals):
        if not authorized(self.env) and (vals.get('gt_recovery_reminder_id') or self.sudo().filtered('gt_recovery_reminder_id')):
            raise AccessError('Recovery mail payload and outcome are protected.')
        return super().write(vals)

    def unlink(self):
        if not authorized(self.env) and self.sudo().filtered('gt_recovery_reminder_id'):
            raise AccessError('Recovery mail payload is managed internally.')
        return super().unlink()

    def _recovery_claim(self):
        self.ensure_one()
        reminder = self.gt_recovery_reminder_id
        if not reminder:
            return False
        reminder._lock()
        self.invalidate_recordset()
        if reminder.state != 'queued' or reminder.mail_id != self or self.state != 'outgoing':
            return False
        reason = reminder._eligibility()
        if not reason and reminder.cart_access_digest != hashlib.sha256((reminder.sale_order_id.access_token or '').encode()).hexdigest():
            reason = 'CART_CREDENTIAL_CHANGED'
        if not reason and reminder.offer_id and not reminder.offer_id._email_digest_exists(reminder.reminder_type):
            reason = 'CREDENTIAL_REVOKED'
        if reason:
            if reason == 'DEFER_PAYMENT':
                mail_internal(self).write({'scheduled_date': fields.Datetime.add(fields.Datetime.now(), minutes=5)})
                reminder._event(reason)
            else:
                reminder._suppress(reason)
            return False
        reminder._update({'state': 'delivery_uncertain', 'handoff_at': fields.Datetime.now(),
                          'attempt_count': reminder.attempt_count + 1, 'failure_reason_code': 'HANDOFF_CLAIMED'})
        reminder._event('HANDOFF_%s' % reminder.attempt_count)
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_native_owned_episode=%s WHERE id=%s',
                            [reminder.abandonment_episode_key, reminder.sale_order_id.id])
        reminder.sale_order_id.invalidate_recordset(['gt_recovery_native_owned_episode'])
        return True

    def send(self, auto_commit=False, raise_exception=False, post_send_callback=None):
        self.check_access('write')
        recovery = self.sudo().filtered('gt_recovery_reminder_id')
        if recovery and not auto_commit:
            # Reject a mixed manual batch before unrelated mail can reach SMTP.
            raise UserError('Recovery messages are processed only by the standard scheduled mail queue.')
        ordinary = self - recovery
        result = super(RecoveryMail, ordinary).send(auto_commit=auto_commit, raise_exception=raise_exception,
                                                   post_send_callback=post_send_callback) if ordinary else True
        if recovery:
            for mail in recovery:
                dispatch_recovery_mail(self.env.registry, mail.id, mail.gt_recovery_reminder_id.company_id.id)
                if post_send_callback:
                    post_send_callback(mail.ids)
        return result

    def _send(self, *args, **kwargs):
        recovery = self.sudo().filtered('gt_recovery_reminder_id')
        if recovery and self.env.context.get(HANDOFF_KEY) is not MAIL_CAPABILITY:
            raise AccessError('Recovery transport requires a durable handoff claim.')
        return super()._send(*args, **kwargs)

    def _postprocess_sent_message(self, success_pids, success_emails, failure_reason=False, failure_type=None):
        recovery = self.filtered('gt_recovery_reminder_id')
        for mail in recovery:
            mail_internal(mail).write({'gt_recovery_processed_at': fields.Datetime.now()})
            if failure_type and mail.state != 'sent':
                mail_internal(mail).write({'failure_type': failure_type})
        # Defer recovery auto-delete until business evidence is persisted in a
        # fresh transaction. Ordinary outgoing mail retains native processing.
        ordinary = self - recovery
        return super(RecoveryMail, ordinary)._postprocess_sent_message(success_pids, success_emails, failure_reason, failure_type) if ordinary else True

    def _recovery_finalize(self):
        self.ensure_one()
        reminder = self.gt_recovery_reminder_id
        if not reminder:
            return
        reminder._lock()
        self.invalidate_recordset()
        if self.state not in ('sent', 'exception'):
            return
        reminder._outcome(self, self.failure_type or None, processed_at=self.gt_recovery_processed_at)
        # Native retention policy now runs AFTER the durable business update in
        # this same transaction. A rollback preserves both mail and claim.
        super(RecoveryMail, mail_internal(self))._postprocess_sent_message([], [], failure_type=self.failure_type or None)


class RecoveryTemplate(models.Model):
    _inherit = 'mail.template'

    def send_mail_batch(self, res_ids, *args, **kwargs):
        if self.model == 'gt.cart.recovery.reminder' and not authorized(self.env):
            raise AccessError('Recovery templates require reminder authorization.')
        if self.model == 'sale.order':
            native = self.env.ref('website_sale.mail_template_sale_cart_recovery', raise_if_not_found=False)
            websites = self.env['website'].sudo().search([('gt_recovery_automation_enabled', '=', True)])
            if self == native or self.id in websites.cart_recovery_mail_template_id.ids:
                orders = self.env['sale.order'].browse(res_ids)
                orders._recovery_native_guard()
        return super().send_mail_batch(res_ids, *args, **kwargs)


class RecoveryComposer(models.TransientModel):
    _inherit = 'mail.compose.message'

    def _prepare_mail_values(self, res_ids):
        if self.model == 'gt.cart.recovery.reminder':
            raise AccessError('Recovery reminders use only authorized reminder delivery.')
        if self.model == 'sale.order':
            native = self.env.ref('website_sale.mail_template_sale_cart_recovery', raise_if_not_found=False)
            if self.env.context.get('website_sale_send_recovery_email') or self.template_id == native:
                self.env['sale.order'].browse(res_ids)._recovery_native_guard()
        return super()._prepare_mail_values(res_ids)
