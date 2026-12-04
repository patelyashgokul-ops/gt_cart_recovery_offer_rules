import logging
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain
from odoo.tools import SQL
from .recovery_rule import MANAGER

NATIVE_SCOPE = object()
_logger = logging.getLogger(__name__)


class AutomationWebsite(models.Model):
    _inherit = 'website'

    gt_recovery_automation_enabled = fields.Boolean(string='Enable recovery automation', default=False, copy=False, groups=MANAGER)
    gt_recovery_email_enabled = fields.Boolean(string='Send automatic customer emails', default=False, copy=False, groups=MANAGER)
    gt_recovery_activated_at = fields.Datetime(readonly=True, copy=False, groups=MANAGER)
    gt_recovery_email_activated_at = fields.Datetime(readonly=True, copy=False, groups=MANAGER)
    gt_recovery_last_processed_at = fields.Datetime(readonly=True, copy=False, groups=MANAGER)
    gt_recovery_activation_summary = fields.Text(compute='_compute_recovery_activation_summary', groups=MANAGER)

    def _compute_recovery_activation_summary(self):
        for website in self:
            rules = self.env['gt.cart.recovery.rule'].search([('website_id', '=', website.id), ('active', '=', True)])
            details = [self.env._('Website: %s. Automatic customer emails: %s. Native follow-up configured: %s (paused while custom automation owns this website).',
                                  website.name, 'enabled' if website.gt_recovery_email_enabled else 'disabled',
                                  'yes' if website.send_abandoned_cart_followup else 'no')]
            for rule in rules:
                details.append(self.env._('%s: first reminder after %s hours of abandonment; offer valid %s hours; second reminder %s, delay %s hours after outgoing success.',
                                          rule.name, rule.abandonment_delay_hours, rule.offer_validity_hours,
                                          'enabled' if rule.second_reminder_enabled else 'disabled', rule.second_reminder_delay_hours))
            website.gt_recovery_activation_summary = '\n'.join(details)

    @api.model_create_multi
    def create(self, vals_list):
        protected = {'gt_recovery_activated_at', 'gt_recovery_email_activated_at', 'gt_recovery_last_processed_at'}
        control_fields = protected | {'gt_recovery_automation_enabled', 'gt_recovery_email_enabled'}
        if any('default_' + name in self.env.context for name in control_fields):
            raise AccessError('Automation activation cannot be supplied through context defaults.')
        if any(protected & v.keys() for v in vals_list):
            raise AccessError('Automation timestamps are maintained internally.')
        if any(v.get('gt_recovery_automation_enabled') or v.get('gt_recovery_email_enabled') for v in vals_list):
            raise ValidationError('Create the website first, then activate recovery after reviewing its settings.')
        return super().create(vals_list)

    def write(self, vals):
        protected = {'gt_recovery_activated_at', 'gt_recovery_email_activated_at', 'gt_recovery_last_processed_at'}
        if protected & vals.keys():
            raise AccessError('Automation timestamps are maintained internally.')
        controls = {'gt_recovery_automation_enabled', 'gt_recovery_email_enabled', 'gt_cart_recovery_enabled'}
        if controls & vals.keys():
            for website in self:
                website._check_recovery_company(website.company_id.id)
                if vals.get('gt_recovery_email_enabled') and not vals.get('gt_recovery_automation_enabled', website.gt_recovery_automation_enabled):
                    raise ValidationError('Enable recovery automation before customer email delivery.')
            # Lock carts before settings mutation, matching the common business lock order.
            reminders = self.env['gt.cart.recovery.reminder'].sudo().search([
                ('website_id', 'in', self.ids), ('state', 'in', ['pending', 'queued', 'failed'])], order='sale_order_id,id')
            for reminder in reminders:
                reminder._lock()
            for website in self:
                updates = dict(vals)
                previous = {name: website[name] for name in controls}
                if vals.get('gt_recovery_automation_enabled') and not website.gt_recovery_automation_enabled:
                    updates['gt_recovery_activated_at'] = fields.Datetime.now()
                if vals.get('gt_recovery_email_enabled') and not website.gt_recovery_email_enabled:
                    updates['gt_recovery_email_activated_at'] = fields.Datetime.now()
                if vals.get('gt_recovery_automation_enabled') is False or vals.get('gt_cart_recovery_enabled') is False:
                    updates['gt_recovery_email_enabled'] = False
                if vals.get('gt_cart_recovery_enabled') is False:
                    updates['gt_recovery_automation_enabled'] = False
                super(AutomationWebsite, website).write(updates)
                from .recovery_event import RecoveryEvent
                for name in controls & updates.keys():
                    if previous[name] != website[name]:
                        super(RecoveryEvent, self.env['gt.cart.recovery.event'].sudo()).create({
                            'company_id': website.company_id.id, 'website_id': website.id,
                            'event_type': 'automation_configuration', 'user_id': self.env.uid,
                            'reason_code': name.upper() + ('_ENABLED' if website[name] else '_DISABLED'),
                        })
            for reminder in reminders:
                if any(vals.get(name) is False for name in controls):
                    reminder._suppress('AUTOMATION_DISABLED')
            return True
        return super().write(vals)

    def _cron_send_abandoned_cart_email(self):
        # Scope only the native cron's computed search; unmanaged behavior stays native.
        return super(AutomationWebsite, self.with_context(_gt_native_recovery_scope=NATIVE_SCOPE))._cron_send_abandoned_cart_email()


class AutomationSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    gt_recovery_automation_enabled = fields.Boolean(related='website_id.gt_recovery_automation_enabled', readonly=False, groups=MANAGER)
    gt_recovery_email_enabled = fields.Boolean(related='website_id.gt_recovery_email_enabled', readonly=False, groups=MANAGER)
    gt_recovery_activated_at = fields.Datetime(related='website_id.gt_recovery_activated_at', groups=MANAGER)
    gt_recovery_last_processed_at = fields.Datetime(related='website_id.gt_recovery_last_processed_at', groups=MANAGER)
    gt_recovery_activation_summary = fields.Text(related='website_id.gt_recovery_activation_summary', groups=MANAGER)


class AutomationOrder(models.Model):
    _inherit = 'sale.order'

    gt_recovery_next_scan = fields.Datetime(default=fields.Datetime.now, readonly=True, copy=False, index=True)
    gt_recovery_native_owned_episode = fields.Char(readonly=True, copy=False, index=True, groups=MANAGER)

    def _search_abandoned_cart(self, operator, value):
        result = super()._search_abandoned_cart(operator, value)
        if result is not NotImplemented and self.env.context.get('_gt_native_recovery_scope') is NATIVE_SCOPE:
            result = Domain(result) & Domain('website_id.gt_recovery_automation_enabled', '=', False)
            result &= Domain.custom(to_sql=lambda table: SQL(
                "COALESCE(%s, '') != COALESCE(%s, 'initial')",
                table.gt_recovery_native_owned_episode, table.gt_recovery_episode))
        return result

    def _recovery_native_owned(self):
        return self.website_id.gt_recovery_automation_enabled or self.gt_recovery_native_owned_episode == (self.gt_recovery_episode or 'initial')

    def _recovery_native_guard(self):
        if self.sudo().filtered(lambda order: order._recovery_native_owned()):
            raise ValidationError('This website uses Cart Recovery automation. Use its authorized reminder actions.')

    def action_recovery_email_send(self):
        self._recovery_native_guard()
        return super().action_recovery_email_send()

    def _cart_recovery_email_send(self):
        unmanaged = self.filtered(lambda order: not order.sudo()._recovery_native_owned())
        if unmanaged:
            return super(AutomationOrder, unmanaged)._cart_recovery_email_send()

    def message_post(self, **kwargs):
        if self.env.context.get('website_sale_send_recovery_email'):
            self._recovery_native_guard()
        return super().message_post(**kwargs)

    def _notify_thread(self, message, **kwargs):
        if self.env.context.get('website_sale_send_recovery_email'):
            self._recovery_native_guard()
        return super()._notify_thread(message, **kwargs)

    def _message_mail_after_hook(self, mails):
        # Native multi-cart composers generate mail directly, then invoke this
        # hook BEFORE force_send or their scheduler commit boundary.
        if self.env.context.get('website_sale_send_recovery_email'):
            self._recovery_native_guard()
        return super()._message_mail_after_hook(mails)

    def write(self, vals):
        if {'gt_recovery_next_scan', 'gt_recovery_native_owned_episode'} & vals.keys():
            raise AccessError('Scan progress is maintained internally.')
        if {'website_id', 'company_id'} & vals.keys():
            self.check_access('write')
            for order in self.sorted('id'):
                if not any(name in vals and vals[name] != order[name].id for name in ('website_id', 'company_id')):
                    continue
                order._recovery_lock_cart()
                if (self.env['gt.cart.recovery.offer'].sudo().search_count([('original_order_id', '=', order.id)], limit=1)
                        or self.env['gt.cart.recovery.reminder'].sudo().search_count([('sale_order_id', '=', order.id)], limit=1)):
                    raise ValidationError('A cart with recovery history cannot change website or company. Create a separate cart instead.')
        return super().write(vals)

    def action_confirm(self):
        # Includes purchases without applying a recovery incentive and no-discount carts.
        self.check_access('write')
        for order in self.sorted('id'):
            order._recovery_lock_cart()
        result = super().action_confirm()
        for order in self.filtered(lambda order: order.state == 'sale'):
            reminders = self.env['gt.cart.recovery.reminder'].sudo().search([
                ('sale_order_id', '=', order.id), ('state', 'in', ['pending', 'queued', 'failed'])], order='id')
            for reminder in reminders:
                reminder._lock()
                reminder._suppress('PURCHASE_DETECTED')
            offers = self.env['gt.cart.recovery.offer'].sudo().search([
                ('original_order_id', '=', order.id), ('state', '=', 'active')])
            for offer in offers:
                if not offer._protected_reservation():
                    offer._transition('cancelled', 'PURCHASE_COMPLETED_WITHOUT_OFFER')
        return result


class AutomationOffer(models.Model):
    _inherit = 'gt.cart.recovery.offer'

    automation_check_at = fields.Datetime(default=fields.Datetime.now, readonly=True, copy=False, index=True)

    def action_queue_first_reminder(self):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        reminder = self.env['gt.cart.recovery.reminder']._schedule(self.original_order_id, offer=self)
        reminder.action_queue()
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.cart.recovery.reminder', 'res_id': reminder.id, 'view_mode': 'form'}

    def _transition(self, target, reason):
        result = super()._transition(target, reason)
        if target in ('expired', 'cancelled'):
            reminders = self.env['gt.cart.recovery.reminder'].sudo().search([
                ('offer_id', '=', self.id), ('state', 'in', ['pending', 'queued', 'failed'])], order='id')
            for reminder in reminders:
                reminder._lock()
                reminder._suppress('OFFER_' + target.upper())
        return result


class RecoveryAutomation(models.AbstractModel):
    _name = 'gt.cart.recovery.automation'
    _description = 'Bounded Cart Recovery Automation'

    def _actor(self):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError('Only Recovery Managers may process automation.')

    def _progress(self, processed):
        # Verified API commits: never invoke from ordinary business actions.
        if self.env.context.get('ir_cron_progress_id'):
            return self.env['ir.cron']._commit_progress(processed, remaining=0)
        return True

    @api.model
    def _cron_detect(self, limit=100):
        self._actor()
        if not 1 <= limit <= 100:
            raise ValueError('Batch limit must be 1..100')
        now = fields.Datetime.now()
        candidate_domain = Domain([
            ('company_id', 'in', self.env.companies.ids), ('state', '=', 'draft'),
            ('website_id.gt_cart_recovery_enabled', '=', True),
            ('website_id.gt_recovery_automation_enabled', '=', True),
            '|', ('gt_recovery_next_scan', '=', False), ('gt_recovery_next_scan', '<=', now)])
        candidate_domain &= Domain.custom(to_sql=lambda table: SQL('%s >= %s',
            table.gt_recovery_activity_at, table._join('website_id').gt_recovery_activated_at))
        orders = self.env['sale.order'].sudo().search(candidate_domain,
            order='gt_recovery_next_scan asc nulls first, id', limit=limit)
        processed = 0
        for order in orders:
            try:
                with self.env.cr.savepoint():
                    self._scan_cart(order.with_company(order.company_id), now)
            except ValidationError:
                # Known business validation failure is isolated. Programming and
                # serialization errors propagate to the native scheduler/retry boundary.
                _logger.warning('Recovery candidate %s failed validation; review evaluation history.', order.id)
                with self.env.cr.savepoint():
                    order._recovery_lock_cart()
                    failure = self.env['gt.cart.recovery.service']._result('TECHNICAL_PROCESSING_FAILURE')
                    self.env['gt.cart.recovery.event']._append_cart_result(order, failure)
                    super(AutomationOrder, order).write({'gt_recovery_next_scan': fields.Datetime.add(now, minutes=15)})
            processed += 1
            if not self._progress(1):
                break
        _logger.info('Recovery detection processed %d candidates', processed)
        return processed

    def _scan_cart(self, order, now):
        order._recovery_lock_cart()
        website = order.website_id
        cutoff = website.gt_recovery_activated_at
        if cutoff and order.gt_recovery_activity_at >= cutoff:
            service = self.env['gt.cart.recovery.service'].sudo().with_company(order.company_id)
            existing = self.env['gt.cart.recovery.reminder'].sudo().search([
                ('sale_order_id', '=', order.id), ('abandonment_episode_key', '=', order.gt_recovery_episode or 'initial'),
                ('reminder_type', '=', 'first')], limit=1)
            if not existing:
                result = service._generate(order)
                offer = self.env['gt.cart.recovery.offer'].sudo().browse(result.get('offer_id'))
                if offer or result.get('reminder_eligible'):
                    self.env['gt.cart.recovery.reminder'].sudo().with_company(order.company_id)._schedule(order, result=result, offer=offer)
        super(AutomationOrder, order).write({'gt_recovery_next_scan': fields.Datetime.add(now, minutes=15)})
        super(AutomationWebsite, website).write({'gt_recovery_last_processed_at': now})

    @api.model
    def _cron_reminders(self, limit=100):
        self._actor()
        if not 1 <= limit <= 100:
            raise ValueError('Batch limit must be 1..100')
        now = fields.Datetime.now()
        reminders = self.env['gt.cart.recovery.reminder'].sudo().search([
            ('company_id', 'in', self.env.companies.ids), ('work_at', '<=', now)], order='work_at,id', limit=limit)
        processed = 0
        for reminder in reminders:
            with self.env.cr.savepoint():
                reminder = reminder.with_company(reminder.company_id)
                reminder._lock()
                reminder._update({'work_at': fields.Datetime.add(now, minutes=5)})
                if reminder.state in ('queued', 'delivery_uncertain') and reminder.mail_id.state in ('sent', 'exception'):
                    reminder.mail_id._recovery_finalize()
                if reminder.expires_at <= now:
                    if reminder.state in ('pending', 'queued', 'failed'):
                        reminder._suppress('EXPIRED')
                    reminder._purge_expired_payload()
                elif reminder.state == 'pending':
                    reminder._queue()
                elif reminder.state == 'failed':
                    reminder._retry()
                elif reminder.state == 'queued':
                    mail = reminder.mail_id
                    if not mail:
                        reminder._update({'state': 'delivery_uncertain', 'failure_reason_code': 'MISSING_MAIL'})
                        reminder._event('MISSING_MAIL')
                    elif mail.state == 'cancel':
                        reminder._suppress('MAIL_CANCELLED')
                    elif mail.state in ('sent', 'exception'):
                        mail._recovery_finalize()
                    else:
                        reason = reminder._eligibility()
                        if reason and reason != 'DEFER_PAYMENT':
                            reminder._suppress(reason)
                elif reminder.state == 'delivery_uncertain' and reminder.mail_id.state in ('sent', 'exception'):
                    reminder.mail_id._recovery_finalize()
                reminder._sync_offer_status()
                if now < reminder.expires_at and reminder.state == 'sent' and reminder.reminder_type == 'first':
                    self.env['gt.cart.recovery.reminder']._schedule(reminder.sale_order_id, first=reminder)
                    reminder._update({'work_at': False})
                elif reminder.state in ('suppressed', 'cancelled', 'delivery_uncertain') or (reminder.state == 'sent' and reminder.reminder_type == 'second'):
                    reminder._update({'work_at': reminder.expires_at if reminder.mail_id else False})
                elif reminder.state == 'failed' and not reminder.next_retry_at:
                    reminder._update({'work_at': reminder.expires_at if reminder.mail_id else False})
            processed += 1
            if not self._progress(1):
                break
        _logger.info('Recovery reminders processed %d records', processed)
        return processed

    @api.model
    def _cron_expire(self, limit=100):
        self._actor()
        if not 1 <= limit <= 100:
            raise ValueError('Batch limit must be 1..100')
        now = fields.Datetime.now()
        offers = self.env['gt.cart.recovery.offer'].sudo().search([
            ('company_id', 'in', self.env.companies.ids), ('state', '=', 'active'),
            ('automation_check_at', '<=', now)], order='automation_check_at,id', limit=limit)
        processed = 0
        for offer in offers:
            with self.env.cr.savepoint():
                offer = offer.with_company(offer.company_id)
                offer._lock_redemption()
                offer._internal_update({'automation_check_at': fields.Datetime.add(now, minutes=15)})
                reservation = offer._protected_reservation()
                if reservation:
                    reservation.transaction_id._recovery_sync()
                    if (reservation.state == 'pending' and reservation.validated_at
                            and reservation.validated_at <= fields.Datetime.subtract(now, hours=72)):
                        offer._audit_redemption('payment_pending', 'STALE_PROTECTED_RESERVATION', once=True)
                    if offer.expires_at <= now:
                        offer._revoke_credential()
                        offer._audit_redemption('payment_pending', 'EXPIRY_PAYMENT_DEFERRED', once=True)
                        for reminder in self.env['gt.cart.recovery.reminder'].sudo().search([
                                ('offer_id', '=', offer.id), ('state', 'in', ['pending', 'queued', 'failed'])]):
                            reminder._lock()
                            reminder._suppress('EXPIRED_DURING_PAYMENT')
                    # Preserve active association/amount until native reconciliation.
                elif offer.original_order_id.state == 'sale':
                    offer._transition('cancelled', 'PURCHASE_COMPLETED_WITHOUT_OFFER')
                elif offer.expires_at <= now:
                    offer._transition('expired', 'ABSOLUTE_EXPIRY_REACHED')
            processed += 1
            if not self._progress(1):
                break
        _logger.info('Recovery expiry reconciled %d offers', processed)
        return processed
