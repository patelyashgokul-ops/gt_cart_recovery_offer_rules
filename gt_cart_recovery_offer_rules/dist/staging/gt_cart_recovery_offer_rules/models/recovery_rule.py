from math import isfinite

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError


MANAGER = "gt_cart_recovery_offer_rules.group_recovery_manager"


class RecoveryRule(models.Model):
    _name = "gt.cart.recovery.rule"
    _description = "Cart Recovery Rule"
    _order = "sequence, id"
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=False)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    website_id = fields.Many2one("website", required=True, check_company=True, ondelete="restrict")
    sequence = fields.Integer(default=10, help="Rules are selected by sequence then ID. The first rule meeting amount and delay wins; category or margin rejection never falls back to another rule.")
    currency_id = fields.Many2one(related="company_id.currency_id")
    minimum_cart_amount = fields.Float()
    minimum_margin_percent = fields.Float(default=20, required=True, groups=MANAGER,
        help='Minimum estimated gross product margin after recovery discount: (untaxed eligible revenue minus estimated product cost) / untaxed eligible revenue. This is margin, not markup on cost; shipping, fees and operating costs are excluded.')
    maximum_discount_percent = fields.Float(default=10, required=True, groups=MANAGER)
    maximum_discount_amount = fields.Float(groups=MANAGER)
    maximum_discount_amount_enabled = fields.Boolean(groups=MANAGER)
    fixed_cap_defined = fields.Boolean(groups=MANAGER, copy=False)
    abandonment_delay_hours = fields.Float(default=2, required=True)
    offer_validity_hours = fields.Float(default=48, required=True,
        help='Validity from offer issuance. Expiry blocks new use immediately, even before scheduled cleanup. A valid protected payment already in progress remains subject to reconciliation.')
    second_reminder_enabled = fields.Boolean()
    second_reminder_delay_hours = fields.Float(default=24, required=True,
        help='Delay after verified successful outgoing processing of the first reminder. A purchase, protected payment, expiry or communication opt-out suppresses or defers further contact.')
    excluded_category_ids = fields.Many2many("product.category")
    no_discount_reminder_enabled = fields.Boolean()
    notes = fields.Text()

    _numeric_fields = (
        "minimum_cart_amount", "minimum_margin_percent", "maximum_discount_percent",
        "maximum_discount_amount", "abandonment_delay_hours", "offer_validity_hours",
        "second_reminder_delay_hours",
    )

    @api.model
    def _prepare_configuration(self, values):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError(self.env._("Only cart recovery managers can configure rules."))
        if "fixed_cap_defined" in values:
            raise AccessError(self.env._("The fixed cap status is maintained by the rule."))
        if "company_id" in values and values["company_id"] not in self.env.companies.ids:
            raise AccessError(self.env._("The rule company is outside your active companies."))
        values = dict(values)
        for name in self._numeric_fields:
            if name not in values:
                continue
            try:
                if isfinite(float(values[name])):
                    continue
            except (TypeError, ValueError, OverflowError):
                pass
            raise ValidationError(self.env._("Rule amounts and durations must be finite numbers."))
        # Retain configured precision. The engine applies the order currency increment.
        for name in ("minimum_cart_amount", "maximum_discount_amount"):
            if name in values and float(values[name]) < 0:
                raise ValidationError(self.env._("Rule amounts cannot be negative."))
        if "maximum_discount_amount" in values:
            values["fixed_cap_defined"] = values["maximum_discount_amount"] is not False
        return values

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([
            self._prepare_configuration(values) | {
                "fixed_cap_defined": (
                    "maximum_discount_amount" in values and values["maximum_discount_amount"] is not False
                ),
            }
            for values in vals_list
        ])

    def write(self, vals):
        values = self._prepare_configuration(vals)
        if {'company_id', 'website_id'} & values.keys():
            self.check_access('write')
            for rule in self.sorted('id'):
                rule._lock_recovery_configuration()
        moving = self.filtered(
            lambda rule: any(name in values and values[name] != rule[name].id
                             for name in ("company_id", "website_id"))
        )
        if moving and (self.env["gt.cart.recovery.offer"].sudo().search_count(
            [("rule_id", "in", moving.ids)], limit=1,
        ) or self.env['gt.cart.recovery.reminder'].sudo().search_count([('rule_id', 'in', moving.ids)], limit=1)):
            raise ValidationError(self.env._("A rule with recovery history cannot change its website or company."))
        return super().write(values)

    def _lock_recovery_configuration(self):
        """Serialize history creation with context moves, including stale waiters."""
        self.ensure_one()
        self.flush_recordset()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_rule WHERE id=%s FOR UPDATE', [self.id])
        self.env.cr.execute('UPDATE gt_cart_recovery_rule SET write_date=write_date WHERE id=%s', [self.id])
        self.invalidate_recordset()

    def copy_data(self, default=None):
        defaults = {"active": False, **(default or {})}
        copied_values = super().copy_data(default=defaults)
        for rule, values in zip(self, copied_values):
            if values is not None and not rule.fixed_cap_defined and "maximum_discount_amount" not in defaults:
                values.pop("maximum_discount_amount", None)
        return copied_values

    @api.constrains("company_id", "website_id", "minimum_cart_amount", "minimum_margin_percent",
                    "maximum_discount_percent", "maximum_discount_amount",
                    "maximum_discount_amount_enabled", "fixed_cap_defined",
                    "abandonment_delay_hours", "offer_validity_hours",
                    "second_reminder_enabled", "second_reminder_delay_hours")
    def _check_configuration(self):
        for rule in self:
            if rule.website_id.company_id != rule.company_id:
                raise ValidationError(self.env._("The website must belong to the rule company."))
            if not all(isfinite(rule[name]) for name in self._numeric_fields):
                raise ValidationError(self.env._("Rule amounts and durations must be finite numbers."))
            if not 0 <= rule.minimum_margin_percent < 100 or not 0 <= rule.maximum_discount_percent < 100:
                raise ValidationError(self.env._("Margin and discount percentages must be between 0 and 100, excluding 100."))
            if min(rule.minimum_cart_amount, rule.maximum_discount_amount) < 0:
                raise ValidationError(self.env._("Rule amounts cannot be negative."))
            if rule.maximum_discount_amount_enabled and not rule.fixed_cap_defined:
                raise ValidationError(self.env._("Enter a fixed discount cap before enabling it."))
            if min(rule.abandonment_delay_hours, rule.offer_validity_hours) <= 0:
                raise ValidationError(self.env._("Abandonment delay and offer validity must be positive."))
            if rule.second_reminder_enabled and not 0 < rule.second_reminder_delay_hours < rule.offer_validity_hours:
                raise ValidationError(self.env._("The second reminder must occur after issuance and before expiry."))
