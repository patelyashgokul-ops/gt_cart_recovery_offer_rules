from odoo import http
from odoo.http import request
from odoo.addons.website_sale.controllers.main import WebsiteSale


class RecoveryCheckout(WebsiteSale):
    def _get_shop_payment_values(self, order, **kwargs):
        values = super()._get_shop_payment_values(order, **kwargs)
        if order._recovery_offer():
            from ..models.payment_preparation import SUPPORTED_PROVIDERS
            providers = values.get('providers_sudo', request.env['payment.provider'])
            allowed = providers.filtered(lambda provider: provider.code in SUPPORTED_PROVIDERS - {'none'})
            values.update({'gt_recovery_payment': True, 'providers_sudo': allowed,
                           'tokens_sudo': request.env['payment.token'], 'allow_token_selection': False})
            methods = values.get('payment_methods_sudo', request.env['payment.method'])
            values['payment_methods_sudo'] = methods.filtered(lambda method: method.provider_id in allowed)
            values['payment_methods_sudo'] = values['payment_methods_sudo'].filtered(
                lambda method: method.provider_id.code != 'custom' or method.code == 'pay_on_invoice')
            values['show_tokenize_input_mapping'] = {provider.id: False for provider in allowed}
        return values

    @http.route()
    def shop_checkout(self, try_skip_step=None, **query_params):
        result = super().shop_checkout(try_skip_step=try_skip_step, **query_params)
        if request.cart:
            request.cart._recovery_touch_customer_activity()
        return result
