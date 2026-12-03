from odoo import http
from odoo.http import request


class RecoveryStop(http.Controller):
    @http.route('/shop/cart/recovery/stop/<string:token>', type='http', auth='public', website=True,
                methods=['GET', 'POST'], csrf=True, sitemap=False)
    def stop(self, token, **kwargs):
        # GET only renders confirmation; scanners must not unsubscribe customers.
        if request.httprequest.method == 'POST':
            request.env['gt.cart.recovery.consent']._stop_from_token(token, request.env.website)
            response = request.render('gt_cart_recovery_offer_rules.recovery_stop_done')
        else:
            response = request.render('gt_cart_recovery_offer_rules.recovery_stop_confirm')
        response.headers.update({'Cache-Control': 'no-store, private', 'Referrer-Policy': 'no-referrer',
                                 'X-Robots-Tag': 'noindex, nofollow'})
        return response
