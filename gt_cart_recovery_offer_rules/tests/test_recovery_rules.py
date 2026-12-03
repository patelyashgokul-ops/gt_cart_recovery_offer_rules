from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form

from .common import ADDON, RecoveryCase


class TestRecoveryRules(RecoveryCase):
    def test_defaults_and_website_settings(self):
        website = self.env["website"].create({"name": "Unmanaged Website"})
        rule = self.make_rule(website)
        self.assertFalse(website.gt_cart_recovery_enabled)
        self.assertFalse(rule.active)
        self.assertEqual(rule.minimum_margin_percent, 20)
        self.assertEqual(rule.maximum_discount_percent, 10)
        self.assertEqual(rule.abandonment_delay_hours, 2)
        self.assertEqual(rule.offer_validity_hours, 48)
        self.assertEqual(rule.second_reminder_delay_hours, 24)
        self.assertFalse(rule.second_reminder_enabled or rule.no_discount_reminder_enabled)
        native_enabled = website.send_abandoned_cart_followup
        website.gt_cart_recovery_enabled = True
        self.assertEqual(website.send_abandoned_cart_followup, native_enabled)
        self.website.gt_cart_recovery_enabled = False
        self.assertTrue(website.gt_cart_recovery_enabled)

    def test_invalid_rule_creation(self):
        invalid_fields = [
            {"minimum_cart_amount": -0.001}, {"minimum_margin_percent": -1},
            {"minimum_margin_percent": 100}, {"maximum_discount_percent": -1},
            {"maximum_discount_percent": 100}, {"maximum_discount_amount": -0.001},
            {"abandonment_delay_hours": 0}, {"offer_validity_hours": -1},
            {"second_reminder_enabled": True, "second_reminder_delay_hours": 48},
            {"second_reminder_enabled": True, "second_reminder_delay_hours": 0},
            {"minimum_margin_percent": float("nan")}, {"minimum_cart_amount": float("inf")},
            {"maximum_discount_amount_enabled": True},
        ]
        for values in invalid_fields:
            with self.subTest(values=values), self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.make_rule(**values)

    def test_fixed_cap_explicit_zero_and_invalid_edits(self):
        rule = self.make_rule(maximum_discount_amount_enabled=True, maximum_discount_amount=0)
        self.assertEqual(rule.maximum_discount_amount, 0)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.rule.write({"maximum_discount_amount_enabled": True})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            rule.write({"maximum_discount_amount": float("-inf")})
        other = self.make_company()
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.make_rule(self.website, company_id=other.id)

    def test_manager_can_configure_rule_in_form(self):
        rules = self.rule.browse().with_user(self.manager)
        with Form(rules, view=f"{ADDON}.recovery_rule_form") as form:
            form.name = "Rule configured in form"
            form.website_id = self.website
            form.maximum_discount_amount_enabled = True
            form.maximum_discount_amount = 0
        rule = form.record
        self.assertTrue(rule.maximum_discount_amount_enabled)
        self.assertEqual(rule.maximum_discount_amount, 0)
        self.assertFalse(rule.active)

    def test_rule_priority_threshold_then_no_stacking(self):
        self.rule.write({"sequence": 10, "maximum_discount_percent": 9})
        first = self.make_rule(active=True, sequence=5, minimum_cart_amount=101, maximum_discount_percent=50)
        self.make_rule(active=True, sequence=10, maximum_discount_percent=20)
        order = self.make_cart(self.line())
        outcome = self.engine._evaluate_cart(order)
        self.assertEqual(outcome["rule_id"], self.rule.id)
        self.assertEqual(outcome["approved_discount"], 9)
        first.minimum_cart_amount = 100
        self.assertEqual(self.engine._evaluate_cart(order)["rule_id"], first.id)
        first.minimum_margin_percent = 60
        self.assert_rejected(self.engine._evaluate_cart(order), "below_minimum_margin")

    def test_snapshot_immutable_and_stricter_limits(self):
        self.rule.write({"minimum_margin_percent": 20, "maximum_discount_percent": 25,
                         "maximum_discount_amount_enabled": True, "maximum_discount_amount": 12})
        order = self.make_cart(self.line())
        offer = self.create_offer(order)
        self.assertEqual(offer.approved_discount, 12)
        self.rule.write({"minimum_margin_percent": 10, "maximum_discount_percent": 50,
                         "maximum_discount_amount_enabled": False})
        self.assertEqual(self.engine._evaluate_cart(order, prior_offer=offer)["approved_discount"], 12)
        self.rule.write({"minimum_margin_percent": 35, "maximum_discount_percent": 20})
        result = self.engine._evaluate_cart(order, prior_offer=offer)
        self.assert_approved(result, amount=7.69, minimum=35)
        self.assertEqual(offer.minimum_margin_percent, 20)
        self.assertEqual(offer.maximum_discount_percent, 25)
        self.assertEqual(offer.fixed_discount_cap, 12)
        self.assertEqual(offer.approved_discount, 12)
        self.rule.active = False
        self.assert_rejected(self.engine._evaluate_cart(order, prior_offer=offer), "no_matching_rule")

    def test_backend_views_for_both_groups(self):
        for user in (self.reader, self.manager):
            for model in ("rule", "offer", "event"):
                for kind in ("list", "form", "search"):
                    view = self.env.ref(f"{ADDON}.recovery_{model}_{kind}")
                    rendered = self.env[view.model].with_user(user).get_view(view.id, kind)["arch"]
                    self.assertIn(f"<{kind}", rendered)
                    if model == "offer" and kind == "form":
                        self.assertEqual("estimated_cost" in rendered, user == self.manager)
        website_admin = self.make_user(
            "recovery-website-admin", f"{ADDON}.group_recovery_manager,base.group_system",
        )
        settings = self.env["res.config.settings"].with_user(website_admin)
        settings_view = self.env.ref("website.res_config_settings_view_form")
        rendered = settings.get_view(settings_view.id, "form")["arch"]
        self.assertTrue("gt_cart_recovery_enabled" in rendered, "Website settings must show the recovery toggle.")
        wizard = settings.create({"website_id": self.website.id})
        self.assertTrue(wizard.gt_cart_recovery_enabled)
        self.assertEqual(wizard.action_gt_recovery_rules()["domain"], [("website_id", "=", self.website.id)])
        wizard.gt_cart_recovery_enabled = False
        self.assertFalse(self.website.gt_cart_recovery_enabled)
