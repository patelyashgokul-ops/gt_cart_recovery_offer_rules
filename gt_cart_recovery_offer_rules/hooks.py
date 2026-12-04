"""Removal safety; standard confirmed sales and payment evidence are retained."""
import secrets

from odoo.exceptions import UserError


def uninstall_hook(env):
    # Uninstall is an administrative maintenance operation. Stop HTTP/cron
    # workers first; locks also serialize any already-running business writes.
    orders = env['sale.order'].sudo().search([('gt_recovery_offer_id', '!=', False)], order='id')
    for order in orders:
        order._recovery_lock_cart()
    reservations = env['gt.cart.recovery.reservation'].sudo()
    if reservations.search_count([
        '|', ('state', 'in', ['pending', 'authorized', 'exception']),
        ('transaction_id.state', 'in', ['draft', 'pending', 'authorized']),
    ], limit=1):
        raise UserError('Settle or cancel all outstanding recovery payments and resolve payment reconciliation exceptions before uninstalling.')
    if reservations.search_count([
        ('state', '=', 'done'), '|', '|',
        ('transaction_id.state', '!=', 'done'),
        ('offer_id.state', '!=', 'redeemed'),
        ('order_id.state', 'not in', ['sale', 'cancel']),
    ], limit=1):
        raise UserError('Finish recovery payment post-processing and order reconciliation before uninstalling.')
    if env['gt.cart.recovery.reminder'].sudo().search_count([
        ('state', '=', 'delivery_uncertain')], limit=1):
        raise UserError('Reconcile uncertain mail handoffs before uninstalling. Stop mail and cron workers before maintenance.')

    from .models.recovery_mail import mail_internal
    from .models.recovery_loyalty import RecoveryProgram, RecoveryCard
    from .models.redemption import internal

    # Purge the private payload before its reminder foreign key is removed.
    mail_internal(env['mail.mail'].sudo().search([
        ('gt_recovery_reminder_id', '!=', False)])).unlink()
    for order in orders.filtered(lambda record: record.state in ('draft', 'sent')):
        offer = order._recovery_offer()
        internal(order._recovery_managed_lines()).unlink()
        if offer.managed_coupon_id:
            internal(order).write({'applied_coupon_ids': [(3, offer.managed_coupon_id.id)]})
        order._recovery_set_offer(False)

    # Retain native loyalty references on confirmed sales, but destroy every
    # reusable code and archive every managed card/program before guards vanish.
    programs = env['loyalty.program'].sudo().with_context(active_test=False).search([
        ('gt_recovery_managed', '=', True)])
    cards = env['loyalty.card'].sudo().with_context(active_test=False).search([
        ('program_id', 'in', programs.ids)])
    for card in cards:
        super(RecoveryCard, card).write({'active': False, 'code': secrets.token_urlsafe(32)})
    super(RecoveryProgram, internal(programs)).write({'active': False})
    # These private tables are intentionally outside ir.model; remove them
    # explicitly so a reinstall cannot resurrect bearer credential digests.
    env.cr.execute('DROP TABLE IF EXISTS gt_cart_recovery_email_secret')
    env.cr.execute('DROP TABLE IF EXISTS gt_cart_recovery_secret')
