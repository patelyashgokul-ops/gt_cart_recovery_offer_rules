import json
from datetime import timedelta
from freezegun import freeze_time
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from .common import RecoveryCase, OFFER, ADDON
from .test_recovery_workflow import TestRecoveryWorkflow
from .test_redemption import TestRedemption


class TestRecoveryDashboard(RecoveryCase):
    cart = TestRecoveryWorkflow.cart
    transaction = TestRedemption.transaction

    def data(self, user=None, **filters):
        return self.env['gt.cart.recovery.dashboard'].with_user(user or self.manager).get_data(
            {'website_id': self.website.id, **filters})

    def issued(self, revenue=200, cost=150, percent=15):
        order = self.cart()
        self.product.standard_price = cost
        self.rule.maximum_discount_percent = percent
        order.order_line.price_unit = revenue
        result = self.env['gt.cart.recovery.service']._generate(order)
        self.assertTrue(result['eligible'], result)
        return order, self.env[OFFER].browse(result['offer_id'])

    def test_empty_and_no_conversion(self):
        data = self.data()
        self.assertEqual(data['counts']['offers'], 0)
        self.assertIsNone(data['counts']['conversion'])
        self.assertEqual(data['financial'], [])
        self.assertEqual(len(data['health']), 3)

    def test_deterministic_ten_offer_fixture(self):
        offers = self.env[OFFER]
        for revenue, cost, percent in [(200, 150, 15), (100, 60, 10), (300, 200, 10)]:
            order, offer = self.issued(revenue, cost, percent)
            self.assertTrue(offer._apply_redemption())
            order.with_user(self.manager).action_confirm()
            order.with_user(self.manager).action_confirm()
            offers |= offer
        for index in range(7):
            _, offer = self.issued()
            if index < 4:
                with freeze_time(offer.expires_at + timedelta(seconds=1)):
                    offer._revalidate()
            elif index == 4:
                offer._transition('cancelled', 'TEST_CANCELLED')
            offers |= offer
        data = self.data()
        counts = data['counts']
        self.assertEqual(counts['offers'], 10)
        self.assertEqual(counts['recovered'], 3)
        self.assertEqual(counts['conversion'], 30)
        self.assertEqual(counts['active'], 2)
        self.assertEqual(data['limitations']['legacy_evaluation_records_without_episode_evidence'], 0)
        self.assertEqual(data['statuses'], {'active': 2, 'redeemed': 3, 'expired': 4, 'cancelled': 1, 'in_flight': 0})
        financial = data['financial'][0]
        for key, expected in [('recovered_revenue', 547.5), ('recovered_cost', 410),
                ('recovered_profit', 137.5), ('recovered_discount', 52.5), ('margin_reduction', 17.5)]:
            self.assertAlmostEqual(financial[key], expected)
        self.assertAlmostEqual(financial['weighted_margin'], 137.5 / 547.5 * 100)
        self.product.standard_price = 180
        self.product.list_price = 900
        self.rule.name = 'Renamed after issuance'
        self.assertEqual(self.data()['financial'], data['financial'])
        self.assertTrue(all(o.issued_rule_name != self.rule.name for o in offers))

    def test_cohort_and_transaction_date_bases(self):
        with freeze_time('2026-10-01 10:00:00'):
            order, offer = self.issued()
            self.assertTrue(offer._apply_redemption())
        with freeze_time('2026-10-02 10:00:00'):
            order.with_user(self.manager).action_confirm()
        data = self.data(period='custom', date_start='2026-10-01', date_end='2026-10-01')
        self.assertEqual(data['counts']['offers'], 1)
        self.assertEqual(data['counts']['recovered'], 0)
        activity = self.data(period='custom', date_start='2026-10-02', date_end='2026-10-02')
        self.assertEqual(activity['counts']['recovered'], 1)
        self.assertEqual(activity['counts']['offers'], 0)
        self.assertIsNone(activity['counts']['conversion'])
        self.assertEqual(data['counts']['conversion'], 100)

    def test_timezone_dst_day_has_correct_utc_length(self):
        self.manager.tz = 'America/New_York'
        data = self.data(period='custom', date_start='2026-11-01', date_end='2026-11-01')
        self.assertEqual(data['basis']['start_utc'], '2026-11-01 04:00:00')
        self.assertEqual(data['basis']['end_utc_exclusive'], '2026-11-02 05:00:00')

    def test_timezone_boundaries_and_invalid_ranges(self):
        self.manager.tz = 'Asia/Kolkata'
        data = self.data(period='custom', date_start='2026-10-01', date_end='2026-10-01')
        self.assertEqual(data['basis']['start_utc'], '2026-09-30 18:30:00')
        self.assertEqual(data['basis']['end_utc_exclusive'], '2026-10-01 18:30:00')
        for filters in [{'period': 'bad'}, {'period': 'custom'},
                {'period': 'custom', 'date_start': '2026-10-02', 'date_end': '2026-10-01'},
                {'domain': []}, {'website_id': '1'}, {'model': 'res.users'}]:
            with self.assertRaises(ValidationError):
                self.data(**filters)

    def test_financial_payload_and_aggregation_security(self):
        _, offer = self.issued()
        reader = self.data(user=self.reader)
        self.assertFalse(reader['manager'])
        self.assertEqual(reader['financial'], [])
        payload = json.dumps(reader)
        for field in ['recovered_cost', 'recovered_profit', 'weighted_margin', 'maximum_safe_discount', 'token_digest']:
            self.assertNotIn(field, payload)
        for field in ['recovered_profit', 'recovered_cost', 'margin_reduction', 'financial_complete']:
            self.assertNotIn(field, offer.with_user(self.reader).fields_get())
            with self.assertRaises(AccessError), self.env.cr.savepoint():
                offer.with_user(self.reader).read([field])
            if field != 'financial_complete':
                with self.assertRaises(AccessError), self.env.cr.savepoint():
                    offer.with_user(self.reader)._read_group([], aggregates=[field + ':sum'])
        portal = self.make_user('phase5-portal', 'base.group_portal')
        for actor in (self.website.user_id, portal):
            with self.assertRaises(AccessError):
                self.data(user=actor)

    def test_cross_company_filters_and_drilldowns(self):
        other = self.make_company('Dashboard inaccessible company')
        website = self.make_website(other)
        with self.assertRaises(AccessError):
            self.data(company_id=other.id)
        with self.assertRaises(AccessError):
            self.data(website_id=website.id)
        order, offer = self.issued()
        dashboard = self.env['gt.cart.recovery.dashboard'].with_user(self.manager)
        action = dashboard.get_action('offers', {'website_id': self.website.id})
        self.assertEqual(self.env[action['res_model']].with_user(self.manager).search(action['domain']), offer)
        for key in ('abandoned', 'recovered', 'active', 'failed', 'exceptions'):
            action = dashboard.get_action(key, {'website_id': self.website.id})
            json.dumps(action)
            records = self.env[action['res_model']].with_user(self.manager).search(action['domain'])
            self.assertEqual(len(records), self.data()['counts'][key])
        with self.assertRaises(AccessError):
            dashboard.get_action('res.users')

    def test_episode_dedup_and_precron_expiry(self):
        order, offer = self.issued()
        for _ in range(3):
            self.env['gt.cart.recovery.service']._generate(order)
        self.assertEqual(self.data()['counts']['abandoned'], 1)
        self.assertEqual(self.data()['counts']['eligible'], 1)
        self.create_offer(self.make_cart(self.line()))
        self.assertEqual(self.data()['counts']['offers'], 1)
        with freeze_time(offer.expires_at + timedelta(seconds=1)):
            self.assertEqual(self.data()['counts']['active'], 0)
            self.assertEqual(offer.state, 'active')
        self.website.gt_cart_recovery_enabled = False
        data = self.data()
        self.assertEqual(data['counts']['active'], 0)
        self.assertEqual(data['statuses']['active'], 0)
        self.assertEqual(data['statuses']['unavailable'], 1)

    def test_missing_snapshots_and_cancelled_recoveries(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        order.with_user(self.manager).action_cancel()
        self.assertEqual(self.data()['counts']['subsequently_cancelled'], 1)
        self.assertEqual(self.data()['counts']['recovered'], 1)
        offer._internal_update({'final_snapshot': False})  # Legacy missing-data fixture only.
        data = self.data()
        self.assertEqual(data['counts']['missing_snapshots'], 1)
        self.assertEqual(data['financial'], [])

    def test_exception_dedup_permissions_and_acknowledgement(self):
        order, offer = self.issued()
        desk = self.env['gt.cart.recovery.exception']
        for _ in range(3):
            desk._record(order, 'MISSING_PRODUCT_COST', offer=offer)
        desk._record(order, 'OFFER_EXPIRED', offer=offer)
        exception = desk.search([('sale_order_id', '=', order.id)])
        self.assertEqual(len(exception), 1)
        self.assertEqual(exception.occurrence_count, 3)
        with self.assertRaises(AccessError):
            exception.with_user(self.reader).action_resolve()
        with self.assertRaises(ValidationError):
            exception.with_user(self.manager).action_resolve()
        exception.with_user(self.manager).write({'responsible_id': self.manager.id, 'resolution_note': 'Reviewed missing cost evidence; configuration corrected.'})
        exception.with_user(self.manager).action_review()
        self.assertEqual(exception.state, 'review')
        exception.with_user(self.manager).action_resolve()
        self.assertEqual(exception.resolved_by, self.manager)
        self.assertEqual(offer.state, 'active')
        desk._record(order, 'MISSING_PRODUCT_COST', offer=offer)
        self.assertEqual(desk.search_count([('sale_order_id', '=', order.id)]), 2)

    def test_fixed_cap_is_not_margin_reduction(self):
        self.rule.write({'maximum_discount_amount_enabled': True, 'maximum_discount_amount': 20})
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        row = self.data()['financial'][0]
        self.assertEqual(row['fixed_cap_reduction'], 10)
        self.assertEqual(row['margin_reduction'], 7.5)
        self.assertEqual(row['recovered_discount'], 12.5)

    def test_mixed_currencies_are_separate_and_filterable(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        currency = self.make_currency(code='XRP5', rate=2)
        foreign = self.make_cart(self.line(price=400), currency=currency)
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_activity_at=%s WHERE id=%s',
            [fields.Datetime.now() - timedelta(hours=3), foreign.id])
        foreign.invalidate_recordset()
        result = self.env['gt.cart.recovery.service']._generate(foreign)
        self.assertTrue(result['eligible'], result)
        other = self.env[OFFER].browse(result['offer_id'])
        self.assertTrue(other._apply_redemption())
        foreign.with_user(self.manager).action_confirm()
        self.assertEqual(len(self.data()['financial']), 2)
        filtered = self.data(currency_id=currency.id)
        self.assertEqual(len(filtered['financial']), 1)
        self.assertEqual(filtered['financial'][0]['currency'], currency.name)
        self.assertEqual(filtered['counts']['offers'], 1)
        self.assertEqual(filtered['counts']['recovered'], 1)
        self.assertEqual(len(self.data(user=self.reader, currency_id=currency.id)['financial']), 0)

    def test_comparisons_preserve_rule_names_and_cohort(self):
        order, offer = self.issued()
        issued_name = self.rule.name
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        self.rule.name = 'Changed name after issue'
        data = self.data()
        row = data['comparisons']['issued_rule_name'][0]
        self.assertIn(issued_name, row['name'])
        self.assertNotIn(self.rule.name, row['name'])
        self.assertEqual(row['conversion'], 100)
        self.assertEqual(row['financial'][0]['revenue'], 187.5)

    def test_native_scheduler_evidence_not_configuration_only(self):
        cron = self.env.ref(ADDON + '.cron_recovery_detect')
        cron.write({'lastcall': False, 'failure_count': 0})
        self.assertEqual(self.data()['health'][0]['status'], 'Not Yet Run')
        cron.write({'lastcall': fields.Datetime.now(), 'failure_count': 1})
        self.assertEqual(self.data()['health'][0]['status'], 'Failed')

    def test_financial_export_and_report_currency_domain(self):
        _, offer = self.issued()
        exporter = self.make_user('phase5-export', ADDON + '.group_recovery_user,base.group_allow_export')
        with self.assertRaises(AccessError):
            offer.with_user(exporter).export_data(['recovered_profit'])
        wizard = self.env['gt.cart.recovery.report.wizard'].with_user(self.manager).create({})
        action = wizard.action_open()
        self.assertIn(('currency_id', '=', self.company.currency_id.id), action['domain'])
        with self.assertRaises(AccessError):
            wizard.with_user(self.reader).action_open()

    def test_pending_payment_is_not_recovered_activity(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        self.transaction(order)
        data = self.data()
        self.assertEqual(data['counts']['recovered'], 0)
        self.assertEqual(data['counts']['conversion'], 0)
        self.assertEqual(data['counts']['active'], 0)
        self.assertEqual(data['counts']['in_flight'], 1)
        self.assertEqual(data['financial'], [])

    def test_no_discount_is_separate_and_later_positive_qualification(self):
        order = self.cart()
        self.rule.write({'maximum_discount_percent': 0, 'no_discount_reminder_enabled': True})
        service = self.env['gt.cart.recovery.service']
        result = service._generate(order)
        self.assertTrue(result['reminder_eligible'])
        self.assertEqual(self.data()['counts']['no_discount'], 1)
        self.assertEqual(self.data()['counts']['eligible'], 0)
        self.assertEqual(self.data()['counts']['offers'], 0)
        self.rule.maximum_discount_percent = 15
        service._generate(order)
        self.assertEqual(self.data()['counts']['abandoned'], 1)
        self.assertEqual(self.data()['counts']['eligible'], 1)
        self.assertEqual(self.data()['counts']['no_discount'], 1)

    def test_unsafe_cost_revalidation_creates_exception_without_revenue(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        self.product.standard_price = 180
        result = offer._revalidate()
        self.assertFalse(result['eligible'])
        case = self.env['gt.cart.recovery.exception'].search([
            ('offer_id', '=', offer.id), ('reason_code', '=', 'CHECKOUT_REJECTED')])
        self.assertEqual(len(case), 1)
        self.assertEqual(case.category, 'financial')
        self.assertFalse(order.transaction_ids)
        self.assertEqual(self.data()['counts']['recovered'], 0)
        self.assertEqual(self.data()['financial'], [])

    def test_filter_option_search_is_bounded_and_authorized(self):
        dashboard = self.env['gt.cart.recovery.dashboard'].with_user(self.reader)
        options = dashboard.get_options('website_id', self.website.name)
        self.assertIn(self.website.id, [row['id'] for row in options])
        self.assertLessEqual(len(options), 51)
        with self.assertRaises(ValidationError):
            dashboard.get_options('res.users', '')
        with self.assertRaises(ValidationError):
            dashboard.get_options('website_id', 'x' * 101)
        with self.assertRaises(AccessError):
            dashboard.with_user(self.website.user_id).get_options('website_id', '')

    def test_stale_payment_review_does_not_force_payment(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        tx = self.transaction(order)
        reservation = offer._protected_reservation()
        offer._internal_update({'automation_check_at': fields.Datetime.to_datetime('1800-01-01')})
        with freeze_time(reservation.validated_at + timedelta(hours=73)):
            self.env['gt.cart.recovery.automation']._cron_expire(limit=1)
        case = self.env['gt.cart.recovery.exception'].search([
            ('offer_id', '=', offer.id), ('reason_code', '=', 'STALE_PROTECTED_RESERVATION')])
        self.assertEqual(len(case), 1)
        self.assertEqual(tx.state, 'draft')
        self.assertEqual(reservation.state, 'pending')
        self.assertEqual(offer.state, 'active')
        self.assertEqual(self.data()['counts']['recovered'], 0)

    def test_rule_company_currency_filters_match_drilldown(self):
        _, first = self.issued()
        second_rule = self.make_rule(active=True, sequence=0, name='Second reporting rule', maximum_discount_percent=15)
        _, second = self.issued()
        self.assertEqual(second.rule_id, second_rule)
        filters = {'website_id': self.website.id, 'company_id': self.company.id,
                   'currency_id': self.company.currency_id.id, 'rule_id': self.rule.id}
        dashboard = self.env['gt.cart.recovery.dashboard'].with_user(self.manager)
        self.assertEqual(dashboard.get_data(filters)['counts']['offers'], 1)
        action = dashboard.get_action('offers', filters)
        self.assertEqual(self.env[OFFER].with_user(self.manager).search(action['domain']), first)
        self.assertEqual(self.data(rule_id=second_rule.id)['counts']['offers'], 1)
        other_rule = self.make_rule(website=self.make_website(self.company), active=True)
        with self.assertRaises(ValidationError):
            self.data(rule_id=other_rule.id)

    def test_exclusive_end_midnight_is_not_previous_day(self):
        self.manager.tz = 'UTC'
        with freeze_time('2026-10-02 00:00:00'):
            self.issued()
        self.assertEqual(self.data(period='custom', date_start='2026-10-01', date_end='2026-10-01')['counts']['offers'], 0)
        self.assertEqual(self.data(period='custom', date_start='2026-10-02', date_end='2026-10-02')['counts']['offers'], 1)

    def test_access_proofs_cannot_be_exported_even_by_manager(self):
        order, offer = self.issued()
        reminder = self.env['gt.cart.recovery.reminder']._schedule(order, offer=offer)
        self.assertNotIn('cart_access_digest', reminder.with_user(self.reader).fields_get())
        with self.assertRaises(AccessError):
            reminder.with_user(self.reader).read(['cart_access_digest'])
        exporter = self.make_user('phase5-manager-export', ADDON + '.group_recovery_manager,base.group_allow_export')
        self.assertFalse(reminder.with_user(exporter).fields_get()['cart_access_digest']['exportable'])
        for records, paths in [(reminder, ['cart_access_digest']), (offer, ['reminder_ids/cart_access_digest']),
                (reminder, ['mail_id/body_html']), (offer, ['reminder_ids/mail_id/body_html'])]:
            with self.assertRaises(AccessError):
                records.with_user(exporter).export_data(paths)

    def test_upgrade_import_does_not_reopen_acknowledged_native_case(self):
        _, offer = self.issued()
        offer._audit_redemption('checkout_rejected', 'CHECKOUT_REJECTED')
        desk = self.env['gt.cart.recovery.exception']
        case = desk.search([('offer_id', '=', offer.id)])
        case.with_user(self.manager).write({'resolution_note': 'Reviewed the recorded condition.'})
        case.with_user(self.manager).action_resolve()
        self.env.flush_all()
        desk.init()
        self.assertEqual(desk.search([('offer_id', '=', offer.id)]), case)
        self.assertEqual(case.state, 'resolved')

    def test_reconciliation_is_excluded_and_statuses_are_exclusive(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        offer._internal_update({'redemption_status': 'exception'})
        offer._audit_redemption('payment_exception', 'PAYMENT_RECONCILIATION_EXCEPTION')
        data = self.data()
        self.assertEqual(data['counts']['recovered'], 0)
        self.assertEqual(data['counts']['conversion'], 0)
        self.assertEqual(data['counts']['in_flight'], 1)
        self.assertEqual(data['financial'], [])
        self.assertEqual(data['statuses']['redeemed'], 0)
        self.assertEqual(data['statuses']['in_flight'], 1)
        self.assertEqual(sum(data['statuses'].values()), 1)

    def test_incomplete_financial_amounts_cannot_be_exported_as_zero(self):
        order, offer = self.issued()
        self.assertTrue(offer._apply_redemption())
        order.with_user(self.manager).action_confirm()
        offer._internal_update({'final_snapshot': False})
        exporter = self.make_user('phase5-incomplete-export', ADDON + '.group_recovery_manager,base.group_allow_export')
        with self.assertRaises(ValidationError):
            offer.with_user(exporter).export_data(['recovered_revenue', 'currency_id'])
        self.assertEqual(offer.with_user(exporter).export_data(['financial_complete'])['datas'], [[False]])

    def test_normal_expiry_rejection_preserves_audit_without_exception(self):
        _, unused = self.issued()
        _, applied = self.issued()
        self.assertTrue(applied._apply_redemption())
        with freeze_time(max(unused.expires_at, applied.expires_at) + timedelta(seconds=1)):
            self.assertFalse(unused._apply_redemption())
            self.assertFalse(applied._revalidate()['eligible'])
        self.assertTrue(unused.event_ids.filtered(lambda event: event.event_type == 'redemption_rejected'))
        self.assertEqual(applied.state, 'expired')
        self.assertFalse(self.env['gt.cart.recovery.exception'].search([
            ('offer_id', 'in', (unused | applied).ids)]))
