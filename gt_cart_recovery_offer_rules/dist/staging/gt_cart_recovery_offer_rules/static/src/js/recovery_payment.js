/** @odoo-module **/
import { patch } from '@web/core/utils/patch';
import { rpc } from '@web/core/network/rpc';
import { _t } from '@web/core/l10n/translation';
import { PaymentForm } from '@payment/interactions/payment_form';

patch(PaymentForm.prototype, {
    async _initiatePaymentFlow(providerCode, optionId, methodCode, flow) {
        if (this.el.dataset.gtRecoveryPayment !== '1') {
            return super._initiatePaymentFlow(...arguments);
        }
        try {
            let values = await this.waitFor(rpc(
                this.paymentContext.transactionRoute, this._prepareTransactionRouteParams()
            ));
            if (values.gt_recovery_prepare) {
                const form = new FormData();
                form.set('csrf_token', odoo.csrf_token);
                form.set('transaction_id', String(values.transaction_id));
                const response = await this.waitFor(fetch('/shop/cart/recovery/payment/prepare', {
                    method: 'POST', credentials: 'same-origin', body: form,
                    headers: { 'Accept': 'application/json' }, cache: 'no-store',
                }));
                values = await response.json();
            }
            if (values.state === 'error') {
                if (values.redirect === '/shop/cart') {
                    // Totals may have changed after safe reward removal. Show
                    // the native cart and notice before any further payment.
                    window.location.assign('/shop/cart');
                    return;
                }
                this._handlePaymentProcessingError(values);
                return;
            }
            const handlers = {
                redirect: this._processRedirectFlow,
                direct: this._processDirectFlow,
                token: this._processTokenFlow,
            };
            await handlers[flow].call(this, providerCode, optionId, methodCode, values);
        } catch {
            // Never render raw provider exceptions or credentials in a dialog.
            this._displayErrorDialog(_t('Payment could not be started'),
                _t('Please review your order or contact the store before trying again.'));
            this._enableButton();
        }
    },
});
