import hashlib
import json
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.http import request


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    gt_recovery_activity_at = fields.Datetime(readonly=True, copy=False, index=True, default=fields.Datetime.now)
    gt_recovery_lock_version = fields.Integer(readonly=True, copy=False, groups='gt_cart_recovery_offer_rules.group_recovery_manager')
    gt_recovery_episode = fields.Char(readonly=True, copy=False)

    def init(self):
        # Legacy carts have no reliable last-customer-activity timestamp. Start a
        # conservative observation period once, rather than guessing from date_order.
        self.env.cr.execute("UPDATE sale_order SET gt_recovery_activity_at = NOW() AT TIME ZONE 'UTC' WHERE website_id IS NOT NULL AND gt_recovery_activity_at IS NULL")

    def _recovery_touch_customer_activity(self):
        # HTTP session ownership, rather than a caller-supplied context flag.
        if not request or not request.session:
            return
        for order in self:
            if (order.state == 'draft' and order.website_id
                    and request.session.get('sale_order_id') == order.id
                    and request.env.website == order.website_id):
                super(SaleOrder, order).write({
                    'gt_recovery_activity_at': fields.Datetime.now(),
                    'gt_recovery_episode': uuid4().hex,
                })

    def _recovery_lock_cart(self):
        self.ensure_one()
        self.flush_recordset()
        self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()

    def _cart_add(self, *args, **kwargs):
        self._recovery_lock_cart()
        return super()._cart_add(*args, **kwargs)

    def _cart_update_line_quantity(self, *args, **kwargs):
        self._recovery_lock_cart()
        return super()._cart_update_line_quantity(*args, **kwargs)

    def _verify_cart_after_update(self):
        result = super()._verify_cart_after_update()
        self._recovery_touch_customer_activity()
        return result

    @api.model_create_multi
    def create(self, values_list):
        if any({'gt_recovery_activity_at', 'gt_recovery_episode', 'gt_recovery_lock_version'} & values.keys() for values in values_list):
            raise AccessError('Customer activity is maintained by verified website interactions.')
        now = fields.Datetime.now()
        return super().create([dict(values, gt_recovery_activity_at=now, gt_recovery_episode=False,
                                    gt_recovery_lock_version=0) for values in values_list])

    def write(self, values):
        if {'gt_recovery_activity_at', 'gt_recovery_episode', 'gt_recovery_lock_version'} & values.keys():
            raise AccessError('Customer activity is maintained by verified website interactions.')
        result = super().write(values)
        if {'partner_id', 'partner_shipping_id', 'partner_invoice_id', 'pricelist_id', 'fiscal_position_id'} & values.keys():
            self._recovery_touch_customer_activity()
        return result

    def _recovery_fingerprint(self):
        self.ensure_one()
        lines = [[line.product_id.id, line.product_uom_id.id, line.product_uom_qty,
                  line.price_unit, line.discount, sorted(line.tax_ids.ids), line.price_subtotal,
                  line.display_type, line.is_delivery, line.is_downpayment,
                  line.reward_id.id, line.coupon_id.id,
                  [[tax.id, tax.amount, tax.amount_type, tax.price_include, tax.sequence,
                    tax.include_base_amount, sorted(tax.children_tax_ids.ids)]
                   for tax in line.tax_ids.sorted('id')]] for line in (self.order_line - self._recovery_managed_lines()).sorted('id')]
        payload = [self.company_id.id, self.website_id.id, self.partner_id.id,
                   self.partner_invoice_id.id, self.partner_shipping_id.id,
                   self.currency_id.id, self.pricelist_id.id, self.fiscal_position_id.id,
                   sorted((self.applied_coupon_ids - self._recovery_offer().managed_coupon_id).ids), sorted(self.code_enabled_rule_ids.ids),
                   sorted(self.coupon_point_ids.ids), lines]
        return hashlib.sha256(json.dumps(payload, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
