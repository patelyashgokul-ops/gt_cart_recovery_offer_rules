from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError

from .recovery_rule import MANAGER


class Website(models.Model):
    _inherit = "website"

    gt_cart_recovery_enabled = fields.Boolean(
        string="Enable Cart Recovery Offer Rules", default=False, groups=MANAGER,
    )

    def write(self, vals):
        if "company_id" in vals:
            moving = self.filtered(lambda website: website.company_id.id != vals["company_id"])
            if moving and self.env["gt.cart.recovery.rule"].sudo().with_context(active_test=False).search_count(
                [("website_id", "in", moving.ids)], limit=1,
            ):
                raise ValidationError(self.env._("A website with cart recovery rules cannot change company."))
        return super().write(vals)

    def action_gt_recovery_rules(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group(MANAGER) or self.company_id not in self.env.companies:
            raise AccessError(self.env._("You cannot configure recovery rules for this website."))
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "gt_cart_recovery_offer_rules.action_recovery_rules"
        )
        return dict(action, domain=[("website_id", "=", self.id)], context={
            "default_website_id": self.id, "default_company_id": self.company_id.id,
        })


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    gt_cart_recovery_enabled = fields.Boolean(
        related="website_id.gt_cart_recovery_enabled", readonly=False, groups=MANAGER,
    )
