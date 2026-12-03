import json
from datetime import timedelta
from freezegun import freeze_time
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from .common import RecoveryCase, OFFER, ADDON
from .test_recovery_workflow import TestRecoveryWorkflow


class TestRecoveryDashboard(RecoveryCase):
    cart = TestRecoveryWorkflow.cart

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
            order.with_user(self.manager).action_confirm()
        data = self.data(period='custom', date_start='2026-10-01', date_end='2026-10-01')
        self.assertEqual(data['counts']['offers'], 1)
        self.assertEqual(data['counts']['recovered'], 1)
        self.assertEqual(self.data(period='custom', date_start='2026-10-02', date_end='2026-10-02')['counts']['recovered'], 0)
        self.assertEqual(data['counts']['conversion'], 100)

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
