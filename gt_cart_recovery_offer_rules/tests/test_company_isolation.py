from odoo.exceptions import AccessError, ValidationError

from .common import ADDON, EVENT, OFFER, RULE, RecoveryCase


class TestCompanyIsolation(RecoveryCase):
    def test_record_rules_all_recovery_models_and_website_scope(self):
        other_company = self.make_company()
        other_site = self.make_website(other_company)
        other_rule = self.make_rule(other_site, active=True)
        other_order = self.make_cart(self.line(), website=other_site)
        other_offer = self.env[OFFER].with_company(other_company)._create_from_cart_evaluation(other_order)
        local_offer = self.create_offer()
        dual_reader = self.make_user(
            "recovery-dual-reader", f"{ADDON}.group_recovery_user", companies=self.company | other_company,
        )
        for model, local, remote in (
            (RULE, self.rule, other_rule),
            (OFFER, local_offer, other_offer),
            (EVENT, local_offer.event_ids[:1], other_offer.event_ids[:1]),
        ):
            domain = [("id", "in", (local | remote).ids)]
            isolated = self.env[model].with_user(self.reader).with_context(allowed_company_ids=[self.company.id])
            self.assertEqual(isolated.search(domain).ids, local.ids)
            with self.assertRaises(AccessError):
                isolated.browse(remote.id).read(["company_id"])
            both = self.env[model].with_user(dual_reader).with_context(
                allowed_company_ids=[self.company.id, other_company.id],
            )
            self.assertCountEqual(both.search(domain).ids, (local | remote).ids)
        with self.assertRaises(AccessError):
            other_rule.with_user(self.manager).write({"minimum_margin_percent": 20})
        with self.assertRaises(AccessError):
            self.env[OFFER].with_user(self.manager)._create_from_cart_evaluation(other_order)
        same_company = self.make_website(self.company)
        local_other_rule = self.make_rule(same_company, active=True)
        self.assertIn(local_other_rule, self.env[RULE].with_user(self.reader).search([]))
        action = same_company.with_user(self.manager).action_gt_recovery_rules()
        self.assertEqual(action["domain"], [("website_id", "=", same_company.id)])

    def test_company_dependent_cost_and_website_reassignment(self):
        other = self.make_company()
        site = self.make_website(other)
        self.make_rule(site, active=True)
        self.product.with_company(other).standard_price = 85
        local_order = self.make_cart(self.line())
        other_order = self.make_cart(self.line(), website=site)
        self.assert_approved(self.engine._evaluate_cart(local_order), amount=10, cost=60)
        other_result = self.engine.with_company(other)._evaluate_cart(other_order)
        self.assert_rejected(other_result, "below_minimum_margin")
        self.assertEqual(other_result["estimated_cost"], 85)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            site.company_id = self.company
