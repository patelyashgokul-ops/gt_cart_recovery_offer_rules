from odoo import http
from odoo.http import request
from odoo.addons.website_sale.controllers.main import WebsiteSale


class RecoveryCheckout(WebsiteSale):
    @http.route()
    def shop_checkout(self, try_skip_step=None, **query_params):
        result = super().shop_checkout(try_skip_step=try_skip_step, **query_params)
        if request.cart:
            request.cart._recovery_touch_customer_activity()
        return result
