import hashlib
import hmac
import json
import copy

from odoo import fields, http
from odoo.http import request
from odoo.exceptions import ValidationError
from odoo.tools import format_amount, format_datetime
from odoo.addons.website_sale.controllers.payment import PaymentPortal
from ..models.payment_preparation import stream_preparation


class RecoveryRedemption(http.Controller):
    @http.route('/shop/cart/recovery/payment/prepare', type='http', auth='public', website=True,
                methods=['POST'], csrf=True, sitemap=False)
    def prepare_payment(self, transaction_id=None, **kwargs):
        offer = self._session_offer()
        if not offer or not isinstance(transaction_id, str) or not transaction_id.isdecimal() or len(transaction_id) > 12:
            return request.make_json_response({'state': 'error', 'state_message': 'This recovery payment is unavailable.'}, status=404)
        reservation = request.env['gt.cart.recovery.reservation'].sudo().search([
            ('offer_id', '=', offer.id), ('transaction_id', '=', int(transaction_id))], limit=1)
        if not reservation:
            return request.make_json_response({'state': 'error', 'state_message': 'This recovery payment is unavailable.'}, status=404)
        try:
            with request.env.cr.savepoint():
                worker_key = reservation._claim_preparation()
        except ValidationError:
            released = reservation._cancel_uninitiated()
            if released:
                offer._invalidate_applied('CHECKOUT_REJECTED')
                request.session['error_promo_code'] = 'This recovery offer is no longer available. Please review your updated cart.'
            values = {'state': 'error', 'state_message':
                'This recovery payment is unavailable. Please review your cart before trying again.'}
            if released:
                values['redirect'] = '/shop/cart'
            return request.make_json_response(values, status=409)
        # Native HTTP commits/closes the claim transaction before iterating this
        # streamed response. The iterator owns fresh read-only/network and
        # persistence cursor boundaries. Native provider utilities require the
        # HTTP context; retain a shallow request shell without its database env.
        context = {'allowed_company_ids': [offer.company_id.id], 'website_id': offer.website_id.id,
                   'lang': request.env.lang}
        preparation_request = copy.copy(request._get_current_object())
        preparation_request.env = None
        response = request.make_response(stream_preparation(request.env.registry, request.env.uid,
            context, reservation.id, worker_key, preparation_request), headers=[('Content-Type', 'application/json'),
            ('Cache-Control', 'no-store, private'), ('Referrer-Policy', 'no-referrer'),
            ('X-Content-Type-Options', 'nosniff')])
        return response
    def _response(self, values=None, status=200):
        response = request.render('gt_cart_recovery_offer_rules.recovery_landing', values or {'message': 'This recovery offer is unavailable.'}, status=status)
        response.headers.update({
            'Cache-Control': 'no-store, private, max-age=0', 'Pragma': 'no-cache',
            'Referrer-Policy': 'no-referrer', 'X-Robots-Tag': 'noindex, nofollow, noarchive',
            'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'self'; script-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        })
        return response

    def _session_offer(self):
        grant = request.session.get('gt_recovery_grant') or {}
        if grant.get('user_id') != request.env.uid or grant.get('website_id') != request.env.website.id:
            return request.env['gt.cart.recovery.offer'].sudo().browse()
        offer = request.env['gt.cart.recovery.offer'].sudo().browse(grant.get('offer_id')).exists()
        if not offer or not grant.get('digest') or not offer._has_credential_digest(grant['digest']):
            return request.env['gt.cart.recovery.offer'].sudo().browse()
        if (offer.company_id != request.env.website.company_id or offer.website_id != request.env.website
                or offer.original_order_id.partner_id != offer.customer_id
                or offer.original_order_id.company_id != offer.company_id
                or offer.original_order_id.website_id != offer.website_id
                or offer.original_order_id.currency_id != offer.currency_id):
            return request.env['gt.cart.recovery.offer'].sudo().browse()
        if request.env.user._is_public():
            proof = hashlib.sha256((offer.original_order_id.access_token or '').encode()).hexdigest()
            if offer.customer_id.user_ids or not hmac.compare_digest(proof, grant.get('cart_proof', '')):
                return request.env['gt.cart.recovery.offer'].sudo().browse()
        elif request.env.user.partner_id != offer.customer_id:
            return request.env['gt.cart.recovery.offer'].sudo().browse()
        return offer.with_company(offer.company_id)

    @http.route('/shop/cart/recovery/<string:token>', type='http', auth='public', website=True,
                methods=['GET'], sitemap=False)
    def recovery_link(self, token, access_token=None, **kwargs):
        offer = request.env['gt.cart.recovery.offer']._authorize_credential(
            token, request.env.website, request.env.user, access_token)
        if not offer:
            return self._response(status=404)
        # No cart reads, restoration, discount application or redemption on GET.
        request.session['gt_recovery_grant'] = {
            'offer_id': offer.id, 'digest': hashlib.sha256(token.encode('ascii')).hexdigest(),
            'user_id': request.env.uid, 'website_id': request.env.website.id,
            'cart_proof': hashlib.sha256((offer.original_order_id.access_token or '').encode()).hexdigest(),
        }
        response = request.redirect('/shop/cart/recovery', code=303)
        response.headers.update({'Cache-Control': 'no-store, private', 'Referrer-Policy': 'no-referrer',
                                 'X-Robots-Tag': 'noindex, nofollow'})
        return response

    @http.route('/shop/cart/recovery', type='http', auth='public', website=True,
                methods=['GET'], sitemap=False)
    def recovery_page(self, **kwargs):
        offer = self._session_offer()
        if not offer:
            return self._response(status=404)
        offer._lock_redemption()
        now = fields.Datetime.now()
        offer._internal_update({'first_access_at': offer.first_access_at or now, 'last_access_at': now})
        offer._audit_redemption('page_accessed', 'AUTHORIZED_PAGE_ACCESS', once=True)
        if offer.state == 'redeemed':
            return self._response({'message': 'This recovery offer has already been used.'})
        if offer.expires_at <= now or offer.state == 'expired':
            return self._response({'message': 'This recovery offer has expired. You can still continue shopping at the current store prices.'})
        if offer.state != 'active':
            return self._response({'message': 'This recovery offer is no longer available.'})
        if offer.original_order_id._recovery_fingerprint() != offer.cart_fingerprint:
            return self._response({'message': 'Your cart has changed and this recovery offer is no longer available. Please review your updated cart.'})
        if offer._protected_reservation():
            return self._response({'message': 'Your payment is being processed. Please review your order before trying again.'})
        order = offer.original_order_id
        # Render primitive, explicitly customer-visible values only, never sudo records.
        lines = [{'name': l.product_id.display_name, 'quantity': l.product_uom_qty}
                 for l in order.order_line - order._recovery_managed_lines() if l.product_id and not l.display_type and not l.is_delivery]
        return self._response({'message': False, 'lines': lines,
            'discount': format_amount(request.env, offer.approved_discount, offer.currency_id),
            'expiry': format_datetime(request.env, offer.expires_at),
            'other_cart': bool(request.session.get('sale_order_id') and request.session['sale_order_id'] != order.id)})

    @http.route('/shop/cart/recovery/accept', type='http', auth='public', website=True,
                methods=['POST'], csrf=True, sitemap=False)
    def recovery_accept(self, replace_cart=None, **kwargs):
        offer = self._session_offer()
        if not offer:
            return self._response(status=404)
        other_id = request.session.get('sale_order_id')
        if other_id and other_id != offer.original_order_id.id and replace_cart != 'yes':
            return self._response({'message': 'Please confirm that you want to switch carts. Your other cart will be preserved.'}, status=409)
        if not offer._apply_redemption():
            return self._response({'message': 'This recovery offer is no longer available. Please review your cart.'}, status=409)
        # Same session authority as native Cart.cart after cart-token verification,
        # with explicit consent and no native merge/cancellation branch.
        if other_id and other_id != offer.original_order_id.id:
            request.session['gt_recovery_preserved_cart_id'] = other_id
        request.session['sale_order_id'] = offer.original_order_id.id
        request.cart = offer.original_order_id
        request.session['website_sale_cart_quantity'] = offer.original_order_id.cart_quantity
        return request.redirect('/shop/cart', code=303)


class RecoveryPaymentPortal(PaymentPortal):
    @http.route()
    def shop_payment_transaction(self, order_id, access_token, amount=None, **kwargs):
        # Authorize with the native portal/cart token before any scoped elevation.
        order = self._document_check_access('sale.order', order_id, access_token)
        offer = order._recovery_offer()
        if offer:
            authorized = RecoveryRedemption()._session_offer()
            if authorized != offer:
                raise ValidationError('This recovery offer is unavailable. Please review your cart.')
            try:
                existing = offer._protected_reservation()
                if existing and existing.preparation_state == 'reserved' and existing.transaction_id.state == 'draft':
                    tx = existing.transaction_id
                    # Resume only the same unchanged provider/method/amount.
                    if (kwargs.get('provider_id') != tx.provider_id.id
                            or kwargs.get('payment_method_id') != tx.payment_method_id.id
                            or kwargs.get('flow') != tx.operation.removeprefix('online_')
                            or amount is not None and tx.currency_id.compare_amounts(float(amount), existing.amount)):
                        raise ValidationError('Please resume the original payment attempt.')
                    offer._validate_checkout(exclude_transaction=tx, reservation=existing)
                    return tx._get_processing_values()
                offer._validate_checkout()
            except ValidationError:
                if existing and existing._cancel_uninitiated():
                    existing = False
                if not offer._protected_reservation():
                    offer._invalidate_applied('CHECKOUT_REJECTED')
                offer._audit_redemption('checkout_rejected', 'CHECKOUT_REJECTED', once=True)
                request.session['error_promo_code'] = 'This recovery offer is no longer available. Please review your updated cart.'
                return {'state': 'error', 'state_message': 'This recovery offer is no longer available. Please review the updated total.', 'redirect': '/shop/cart'}
        return super().shop_payment_transaction(order_id, access_token, amount=amount, **kwargs)
