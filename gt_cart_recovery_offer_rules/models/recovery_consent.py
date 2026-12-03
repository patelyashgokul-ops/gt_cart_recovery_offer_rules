"""Explicit, website-scoped permission evidence; absence of permission fails closed."""
import hashlib
import secrets

from odoo import api, fields, models, tools
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER


class RecoveryConsent(models.Model):
    _name = 'gt.cart.recovery.consent'
    _description = 'Website Recovery Communication Permission'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    website_id = fields.Many2one('website', required=True, check_company=True, ondelete='restrict')
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict')
    email = fields.Char(required=True)
    allowed = fields.Boolean(default=False)
    evidence = fields.Char(required=True, help='Record the permission source, scope and date. Cart abandonment alone is not consent.')
    _scope_unique = models.Constraint('UNIQUE(website_id, partner_id, email)', 'Permission already exists for this recipient and website.')

    def _check_manager(self):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError('Only Recovery Managers may maintain permission evidence.')

    @api.model_create_multi
    def create(self, vals_list):
        self._check_manager()
        return super().create(vals_list)

    def write(self, vals):
        self._check_manager()
        result = super().write(vals)
        if vals.get('allowed') is False:
            for consent in self:
                consent._stop_pending()
        return result

    @api.constrains('email', 'website_id', 'company_id', 'evidence')
    def _validate_scope(self):
        for consent in self:
            if (consent.company_id not in self.env.companies or consent.website_id.company_id != consent.company_id
                    or tools.email_normalize(consent.email) != consent.email or not consent.evidence.strip()):
                raise ValidationError('A normalized email, matching active company and permission evidence are required.')

    def _stop_pending(self):
        reminders = self.env['gt.cart.recovery.reminder'].sudo().search([
            ('website_id', '=', self.website_id.id), ('customer_id', '=', self.partner_id.id),
            ('state', 'in', ['pending', 'queued', 'failed'])], order='sale_order_id,id')
        for reminder in reminders:
            reminder._lock()
            reminder._suppress('COMMUNICATION_REVOKED')

    def init(self):
        self.env.cr.execute('''CREATE TABLE IF NOT EXISTS gt_cart_recovery_stop_secret (
            reminder_id integer PRIMARY KEY REFERENCES gt_cart_recovery_reminder(id) ON DELETE CASCADE,
            digest varchar(64) NOT NULL UNIQUE)''')

    def _issue_stop_token(self, reminder):
        raw = secrets.token_urlsafe(32)
        self.env.cr.execute('INSERT INTO gt_cart_recovery_stop_secret(reminder_id,digest) VALUES (%s,%s) ON CONFLICT (reminder_id) DO UPDATE SET digest=EXCLUDED.digest',
                            [reminder.id, hashlib.sha256(raw.encode()).hexdigest()])
        return raw

    def _stop_from_token(self, token, website):
        if not isinstance(token, str) or len(token) != 43:
            return False
        self.env.cr.execute('SELECT reminder_id FROM gt_cart_recovery_stop_secret WHERE digest=%s', [hashlib.sha256(token.encode()).hexdigest()])
        row = self.env.cr.fetchone()
        reminder = self.env['gt.cart.recovery.reminder'].sudo().browse(row[0]).exists() if row else False
        if not reminder or reminder.website_id != website or reminder.company_id != website.company_id:
            return False
        consent = self.sudo().with_company(website.company_id).search([
            ('website_id', '=', website.id), ('company_id', '=', website.company_id.id),
            ('partner_id', '=', reminder.customer_id.id), ('email', '=', reminder.recipient_snapshot)])
        consent.write({'allowed': False})
        return True
