"""Authorized, bounded reporting. All financial amounts stay in order currency."""
from datetime import datetime, time, timedelta
import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER

USER = 'gt_cart_recovery_offer_rules.group_recovery_user'
OFFER = 'gt.cart.recovery.offer'
REMINDER = 'gt.cart.recovery.reminder'
EXCEPTION = 'gt.cart.recovery.exception'


class RecoveryDashboard(models.AbstractModel):
    _name = 'gt.cart.recovery.dashboard'
    _description = 'Authorized Cart Recovery Dashboard'

    def _options(self, key, search, selected):
        models_by_key = {'company_id': 'res.company', 'website_id': 'website',
                         'rule_id': 'gt.cart.recovery.rule', 'currency_id': 'res.currency'}
        if key not in models_by_key or not isinstance(search, str) or len(search) > 100:
            raise ValidationError('Unsupported filter search.')
        domain = []
        if key == 'company_id':
            domain = [('id', 'in', self.env.companies.ids)]
        elif key in ('website_id', 'rule_id'):
            companies = selected['company_id'].ids if selected.get('company_id') else self.env.companies.ids
            domain = [('company_id', 'in', companies)]
            if key == 'rule_id' and selected.get('website_id'):
                domain.append(('website_id', '=', selected['website_id'].id))
        if search:
            domain.append(('name', 'ilike', search))
        records = self.env[models_by_key[key]].with_context(active_test=False).search_read(
            domain, ['name'], limit=50, order='id desc')
        if selected.get(key) and selected[key].id not in [r['id'] for r in records]:
            records.append({'id': selected[key].id, 'name': selected[key].name})
        return records

    @api.model
    def get_options(self, key, search='', filters=None):
        _, selected, _, _, _ = self._filters(filters)
        return self._options(key, search, selected)

    def _filters(self, filters):
        if not self.env.user.has_group(USER) or not self.env.user._is_internal():
            raise AccessError('The recovery dashboard requires an internal Recovery User.')
        filters = filters or {}
        if not isinstance(filters, dict) or set(filters) - {
                'period', 'date_start', 'date_end', 'company_id', 'website_id', 'rule_id', 'currency_id'}:
            raise ValidationError('Unsupported dashboard filters.')
        base = [('company_id', 'in', self.env.companies.ids)]
        selected = {}
        for key, model in [('company_id', 'res.company'), ('website_id', 'website'),
                           ('rule_id', 'gt.cart.recovery.rule'), ('currency_id', 'res.currency')]:
            value = filters.get(key)
            if value in (None, False, ''):
                continue
            if type(value) is not int or value <= 0:
                raise ValidationError('Filter identifiers must be positive integers.')
            record = self.env[model].with_context(active_test=False).browse(value).exists()
            if not record:
                raise ValidationError('The selected filter record does not exist.')
            record.check_access('read')
            company = record if key == 'company_id' else record.company_id if key in ('website_id', 'rule_id') else False
            if company and company not in self.env.companies:
                raise AccessError('The selected filter is outside the active companies.')
            selected[key] = record
            base.append((key, '=', value))
        website = selected.get('website_id')
        rule = selected.get('rule_id')
        company = selected.get('company_id')
        if ((website and company and website.company_id != company)
                or (rule and website and rule.website_id != website)
                or (rule and company and rule.company_id != company)):
            raise ValidationError('Company, website and rule filters must match.')
        try:
            zone = pytz.timezone(self.env.user.tz or 'UTC')
        except pytz.UnknownTimeZoneError:
            zone = pytz.UTC
        today = fields.Datetime.now().replace(tzinfo=pytz.UTC).astimezone(zone).date()
        period = filters.get('period', '30d')
        end = today
        if period == 'today':
            start = today
        elif period in ('7d', '30d'):
            start = today - timedelta(days=int(period[:-1]) - 1)
        elif period == 'month':
            start = today.replace(day=1)
        elif period == 'last_month':
            end = today.replace(day=1) - timedelta(days=1)
            start = end.replace(day=1)
        elif period == 'custom':
            try:
                start = fields.Date.to_date(filters.get('date_start'))
                end = fields.Date.to_date(filters.get('date_end'))
            except (TypeError, ValueError):
                raise ValidationError('Enter valid start and end dates.')
            if not start or not end:
                raise ValidationError('Both dates are required.')
        else:
            raise ValidationError('Unsupported reporting period.')
        if start > end or (end - start).days > 366:
            raise ValidationError('Select a valid date range of at most 367 days.')
        def utc(day):
            midnight = datetime.combine(day, time.min)
            try:
                boundary = zone.localize(midnight, is_dst=None)
            except pytz.AmbiguousTimeError:
                boundary = min(zone.localize(midnight, is_dst=True), zone.localize(midnight, is_dst=False))
            except pytz.NonExistentTimeError:
                boundary = zone.normalize(zone.localize(midnight, is_dst=False))
            return boundary.astimezone(pytz.UTC).replace(tzinfo=None)
        return base, selected, utc(start), utc(end + timedelta(days=1)), zone.zone

    def _domains(self, filters):
        base, selected, start, end, zone = self._filters(filters)
        # Currency on events/reminders is always the related order currency.
        def scope(currency_path='currency_id'):
            return [(currency_path if k == 'currency_id' else k, op, v) for k, op, v in base]
        def dates(field):
            return [(field, '>=', fields.Datetime.to_string(start)), (field, '<', fields.Datetime.to_string(end))]
        issued = scope() + [('issued_at', '!=', False)] + dates('issued_at')
        redeemed = [('state', '=', 'redeemed'), ('redemption_status', '=', 'redeemed'), ('recovered_order_id', '!=', False)]
        active = scope() + [('state', '=', 'active'), ('expires_at', '>', fields.Datetime.to_string(fields.Datetime.now())),
            ('redemption_status', 'not in', ['pending', 'authorized', 'completed', 'exception']),
            ('token_revoked_at', '=', False), ('original_order_state', '=', 'draft'),
            ('website_recovery_enabled', '=', True), ('rule_id.active', '=', True)]
        events = scope() + dates('event_datetime')
        reminder = scope()
        exceptions = [(('sale_order_id.currency_id' if k == 'currency_id' else 'offer_id.rule_id' if k == 'rule_id' else k), op, v) for k, op, v in base]
        return {
            'offers': (OFFER, issued), 'recovered': (OFFER, scope() + redeemed + dates('redeemed_at')),
            'cohort_redeemed': (OFFER, issued + redeemed), 'active': (OFFER, active),
            'in_flight': (OFFER, scope() + ['|', ('redemption_status', '=', 'exception'), '&',
                ('state', '=', 'active'), ('redemption_status', 'in', ['pending', 'authorized', 'completed'])]),
            'expiring': (OFFER, active + [('expires_at', '<=', fields.Datetime.to_string(fields.Datetime.add(fields.Datetime.now(), hours=24)))]),
            'abandoned': ('gt.cart.recovery.event', events + [('abandonment_recorded', '=', True)]),
            'eligible': ('gt.cart.recovery.event', events + [('positive_episode', '=', True)]),
            'no_discount': ('gt.cart.recovery.event', events + [('no_discount_episode', '=', True)]),
            'sent': (REMINDER, reminder + dates('sent_at') + [('state', '=', 'sent')]),
            'pending': (REMINDER, reminder + [('state', 'in', ['pending', 'queued'])]),
            'failed': (REMINDER, reminder + [('state', '=', 'failed')]),
            'uncertain': (REMINDER, reminder + [('state', '=', 'delivery_uncertain')]),
            'exceptions': (EXCEPTION, exceptions + [('state', '!=', 'resolved')]),
            'payment_exceptions': (EXCEPTION, exceptions + [('state', '!=', 'resolved'), ('category', '=', 'payment')]),
            'margin_exceptions': (EXCEPTION, exceptions + [('state', '!=', 'resolved'), ('category', '=', 'financial')]),
            'retry_exhausted': (REMINDER, reminder + [('state', '=', 'failed'), ('retry_exhausted', '=', True)]),
            'financial': (OFFER, scope() + redeemed + dates('redeemed_at') + [('financial_complete', '=', True)]),
        }, (selected, start, end, zone)

    @api.model
    def get_data(self, filters=None):
        domains, (selected, start, end, zone) = self._domains(filters)
        manager = self.env.user.has_group(MANAGER)
        def count(key):
            model, domain = domains[key]
            return self.env[model].search_count(domain)
        counts = {key: count(key) for key in ('offers', 'active', 'in_flight', 'expiring', 'eligible',
                                             'no_discount', 'sent', 'pending', 'failed', 'uncertain')}
        counts['abandoned'] = self.env['gt.cart.recovery.event']._read_group(
            domains['abandoned'][1], aggregates=['sale_order_id:count_distinct'])[0][0]
        counts['recovered'] = self.env[OFFER]._read_group(domains['recovered'][1],
            aggregates=['recovered_order_id:count_distinct'])[0][0]
        counts['conversion'] = count('cohort_redeemed') / counts['offers'] * 100 if counts['offers'] else None
        legacy_evaluations = self.env['gt.cart.recovery.event'].search_count(domains['abandoned'][1][:-1] + [
            ('episode_instrumented', '=', False), ('event_type', 'in', ['evaluation', 'ineligible', 'technical_failure'])])
        if manager:
            counts['exceptions'] = count('exceptions')
            counts['payment_exceptions'] = count('payment_exceptions')
            counts['margin_exceptions'] = count('margin_exceptions')
            counts['retry_exhausted'] = count('retry_exhausted')
        financial = []
        trend = []
        if manager:
            measures = ['recovered_revenue', 'recovered_cost', 'recovered_profit', 'recovered_discount', 'margin_reduction', 'fixed_cap_reduction']
            for currency, *values in self.env[OFFER]._read_group(domains['recovered'][1] + [('financial_complete', '=', True)],
                    ['currency_id'], [f'{name}:sum' for name in measures]):
                row = dict(zip(measures, values), currency=currency.name, currency_id=currency.id)
                row['weighted_margin'] = row['recovered_profit'] / row['recovered_revenue'] * 100 if row['recovered_revenue'] else None
                financial.append(row)
            counts['missing_snapshots'] = self.env[OFFER].search_count(domains['recovered'][1] + [('financial_complete', '=', False)])
            granularity = 'day' if (end - start).days <= 62 else 'month'
            for date, currency, revenue, orders, requested, approved, used, reduction in self.env[OFFER].with_context(tz=zone)._read_group(
                    domains['recovered'][1] + [('financial_complete', '=', True)],
                    [f'redeemed_at:{granularity}', 'currency_id'], ['recovered_revenue:sum', 'recovered_order_id:count_distinct',
                        'requested_discount:sum', 'approved_discount:sum', 'recovered_discount:sum', 'margin_reduction:sum']):
                trend.append({'period': str(date), 'currency': currency.name, 'currency_id': currency.id,
                    'revenue': revenue, 'orders': orders, 'requested': requested, 'approved': approved, 'used': used, 'margin_reduction': reduction})
            counts['subsequently_cancelled'] = self.env[OFFER].search_count(domains['recovered'][1] + [('recovered_order_state', '=', 'cancel')])
        # Independent paths from the same issue cohort, never a sequential email attribution claim.
        funnel = {'Issued': counts['offers'], 'Applied': self.env[OFFER].search_count(domains['offers'][1] + [('applied_at', '!=', False)]),
                  'Redeemed': count('cohort_redeemed')}
        funnel['First reminder sent'] = self.env[REMINDER].search_count([
            *[('offer_id.' + k, op, v) for k, op, v in domains['offers'][1]],
            ('reminder_type', '=', 'first'), ('state', '=', 'sent')])
        statuses = {s: n for s, n in self.env[OFFER]._read_group(domains['offers'][1], ['state'], ['__count'])}
        reconciliation_count = 0
        for state, count_exceptions in self.env[OFFER]._read_group(
                domains['offers'][1] + [('redemption_status', '=', 'exception')], ['state'], ['__count']):
            statuses[state] = statuses.get(state, 0) - count_exceptions
            reconciliation_count += count_exceptions
        # Split stored active state by expiry/reservation; categories remain disjoint.
        cohort_active = domains['offers'][1] + [('state', '=', 'active')]
        reserved = self.env[OFFER].search_count(cohort_active + [('redemption_status', 'in', ['pending', 'authorized', 'completed'])])
        overdue = self.env[OFFER].search_count(cohort_active + [('redemption_status', 'not in', ['pending', 'authorized', 'completed', 'exception']), ('expires_at', '<=', fields.Datetime.now())])
        remaining_active = statuses.get('active', 0) - reserved - overdue
        statuses['active'] = self.env[OFFER].search_count(domains['offers'][1] + domains['active'][1])
        unavailable = remaining_active - statuses['active']
        if unavailable:
            statuses['unavailable'] = unavailable
        statuses['expired'] = statuses.get('expired', 0) + overdue
        statuses['in_flight'] = reserved + reconciliation_count
        comparisons = {}
        for dimension in ('website_id', 'issued_rule_name'):
            grouping = ['website_id'] if dimension == 'website_id' else ['rule_id', 'issued_rule_name']
            def label(groups):
                if dimension == 'website_id':
                    return '%s [#%s]' % (groups[0].display_name, groups[0].id)
                return '%s [rule #%s]' % (groups[1] or 'Historical rule name not recorded', groups[0].id)
            rows = {}
            issue_groups = self.env[OFFER]._read_group(domains['offers'][1], grouping, ['__count'], limit=200)
            for *groups, issued_count in issue_groups:
                rows[label(groups)] = {'name': label(groups), 'issued': issued_count, 'redeemed': 0, 'financial': []}
            for *groups, redeemed_count in self.env[OFFER]._read_group(domains['cohort_redeemed'][1], grouping, ['__count'], limit=200):
                if label(groups) in rows:
                    rows[label(groups)]['redeemed'] = redeemed_count
            if manager:
                for *groups, currency, revenue, profit, discount in self.env[OFFER]._read_group(
                        domains['recovered'][1] + [('financial_complete', '=', True)], grouping + ['currency_id'],
                        ['recovered_revenue:sum', 'recovered_profit:sum', 'recovered_discount:sum'], limit=200):
                    unavailable = 'N/A' if len(issue_groups) == 200 else 0
                    row = rows.setdefault(label(groups), {'name': label(groups), 'issued': unavailable, 'redeemed': unavailable, 'financial': []})
                    row['financial'].append({'currency': currency.name, 'revenue': revenue,
                        'profit': profit, 'discount': discount, 'weighted_margin': profit / revenue * 100 if revenue else None})
            for row in rows.values():
                row['conversion'] = row['redeemed'] / row['issued'] * 100 if isinstance(row['issued'], int) and row['issued'] else None
            comparisons[dimension] = list(rows.values())
        reminder_performance = [{'mode': mode, 'type': kind, 'state': state, 'count': n}
            for mode, kind, state, n in self.env[REMINDER]._read_group(
                domains['pending'][1][:-1]
                + [('scheduled_at', '>=', fields.Datetime.to_string(start)), ('scheduled_at', '<', fields.Datetime.to_string(end))],
                ['communication_mode', 'reminder_type', 'state'], ['__count'])]
        options = {key: self._options(key, '', selected) for key in ('company_id', 'website_id', 'rule_id', 'currency_id')}
        health = []
        website_health = []
        if manager:
            website_domain = [('company_id', 'in', self.env.companies.ids)]
            if selected.get('company_id'):
                website_domain.append(('company_id', '=', selected['company_id'].id))
            if selected.get('website_id'):
                website_domain.append(('id', '=', selected['website_id'].id))
            elif selected.get('rule_id'):
                website_domain.append(('id', '=', selected['rule_id'].website_id.id))
            website_health = self.env['website'].search_read(website_domain,
                ['name', 'gt_cart_recovery_enabled', 'gt_recovery_automation_enabled', 'gt_recovery_email_enabled',
                 'send_abandoned_cart_followup', 'gt_recovery_last_processed_at'], limit=200)
            for suffix in ('detect', 'reminders', 'expire'):
                cron = self.env.ref('gt_cart_recovery_offer_rules.cron_recovery_' + suffix).sudo()
                health.append({'process': suffix, 'last_completed': fields.Datetime.to_string(cron.lastcall) if cron.lastcall else None,
                    'status': 'Failed' if cron.failure_count else 'Not Yet Run' if not cron.lastcall else
                              'Disabled' if not cron.active else 'Overdue' if cron.nextcall < fields.Datetime.now() - timedelta(minutes=30) else 'Recorded successful run',
                    'consecutive_failures': cron.failure_count})
        recent = self.env[OFFER].search_read(domains['recovered'][1], ['reference', 'redeemed_at'], limit=5, order='redeemed_at desc,id desc')
        return {'counts': counts, 'financial': financial, 'trend': trend, 'funnel': funnel,
                'statuses': statuses, 'health': health, 'website_health': website_health,
                'recent': recent, 'options': options, 'manager': manager, 'comparisons': comparisons,
                'reminder_performance': reminder_performance,
                'limitations': {'legacy_evaluation_records_without_episode_evidence': legacy_evaluations},
                'basis': {'start_utc': str(start), 'end_utc_exclusive': str(end), 'timezone': zone,
                    'currency': 'Separate order-currency totals; no exchange conversion.',
                    'cohort': 'Issue-period offers, outcomes as of now; stages are independent paths.',
                    'activity': 'Successful redemptions in period, including subsequently cancelled orders; not net of returns.',
                    'operations': 'Current state as of refresh; active offers remain subject to checkout revalidation.',
                    'history': 'Abandonment episode reporting begins when episode tracking is installed; earlier unrecorded episodes are incomplete.'}}

    @api.model
    def get_action(self, metric, filters=None):
        domains, _ = self._domains(filters)
        if metric not in domains or (metric in ('exceptions', 'margin_exceptions', 'payment_exceptions', 'financial')
                and not self.env.user.has_group(MANAGER)):
            raise AccessError('This dashboard drill-down is not available.')
        model, domain = domains[metric]
        if metric in ('abandoned', 'recovered'):
            relation = 'recovery_analytics_event_ids' if metric == 'abandoned' else 'recovery_analytics_offer_ids'
            domain = [(relation, 'any', domain)]
            model = 'sale.order'
        self.env[model].check_access('read')
        return {'type': 'ir.actions.act_window', 'name': metric.replace('_', ' ').title(),
                'res_model': model, 'view_mode': 'list,form', 'views': [(False, 'list'), (False, 'form')], 'domain': domain,
                'context': {'create': False}}
