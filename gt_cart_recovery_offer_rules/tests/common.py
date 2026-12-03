from datetime import datetime
from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase, new_test_user


ADDON = "gt_cart_recovery_offer_rules"
RULE = "gt.cart.recovery.rule"
OFFER = "gt.cart.recovery.offer"
EVENT = "gt.cart.recovery.event"
ENGINE = "gt.cart.recovery.margin.engine"


class RecoveryCase(TransactionCase):
    quote_date = datetime(2025, 2, 5, 12)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for model, method in (
            ("ir.mail_server", "send_email"),
            ("payment.transaction", "_send_payment_request"),
        ):
            cls.enterClassContext(patch.object(
                type(cls.env[model]), method,
                side_effect=AssertionError(f"Recovery tests must not call {model}.{method}"),
            ))
        cls.company = cls.env.company
        cls.website = cls.make_website(cls.company)
        cls.customer = cls.env["res.partner"].create({"name": "Recovery Test Customer"})
        cls.unit = cls.env.ref("uom.product_uom_unit")
        cls.product = cls.make_product(cost=60.0)
        cls.rule = cls.make_rule(active=True)
        cls.reader = cls.make_user("recovery-reader", f"{ADDON}.group_recovery_user")
        cls.manager = cls.make_user(
            "recovery-manager",
            f"{ADDON}.group_recovery_manager,sales_team.group_sale_manager",
        )
        cls.engine = cls.env[ENGINE]

    @classmethod
    def make_company(cls, name="Second Recovery Company"):
        return cls.env["res.company"].create({"name": name, "currency_id": cls.company.currency_id.id})

    @classmethod
    def make_website(cls, company, *, enabled=True):
        return cls.env["website"].with_company(company).create({
            "name": f"Test Website {company.name}", "company_id": company.id,
            "gt_cart_recovery_enabled": enabled,
        })

    @classmethod
    def make_rule(cls, website=None, **values):
        website = website or cls.website
        return cls.env[RULE].with_company(website.company_id).create({
            "name": "Recovery Test Rule", "website_id": website.id,
            "company_id": website.company_id.id, **values,
        })

    @classmethod
    def make_user(cls, login, groups, company=None, companies=None):
        company = company or cls.company
        companies = companies or company
        return new_test_user(
            cls.env, login=login, groups=groups, company_id=company.id,
            company_ids=[Command.set(companies.ids)], context={"no_reset_password": True},
        )

    @classmethod
    def make_product(cls, *, cost, name="Recovery Test Product", company=None, **values):
        model = cls.env["product.product"].with_company(company or cls.company)
        return model.create({
            "name": name, "standard_price": cost, "list_price": 100,
            "uom_id": cls.unit.id, "taxes_id": [Command.clear()], **values,
        })

    @classmethod
    def make_currency(cls, *, rounding=0.01, code="XCR", rate=None, company=None):
        currency = cls.env["res.currency"].create({
            "name": code, "symbol": code, "rounding": rounding,
        })
        if rate:
            cls.env["res.currency.rate"].create({
                "name": cls.quote_date.date(), "currency_id": currency.id,
                "company_id": (company or cls.company).root_id.id, "rate": rate,
            })
        return currency

    @classmethod
    def make_uom(cls, factor=2):
        return cls.env["uom.uom"].create({
            "name": "Test Pack", "relative_uom_id": cls.unit.id, "relative_factor": factor,
        })

    @classmethod
    def line(cls, product=None, *, price=100, quantity=1, **values):
        return Command.create({
            "product_id": (product or cls.product).id, "product_uom_qty": quantity,
            "price_unit": price, "tax_ids": [Command.clear()], **values,
        })

    @classmethod
    def make_cart(cls, *lines, website=None, currency=None, **values):
        website = website or cls.website
        company = website.company_id
        currency = currency or company.currency_id
        pricelist = cls.env["product.pricelist"].create({
            "name": "Recovery Test Pricelist", "currency_id": currency.id, "company_id": company.id,
        })
        return cls.env["sale.order"].with_company(company).create({
            "website_id": website.id, "company_id": company.id, "partner_id": cls.customer.id,
            "pricelist_id": pricelist.id, "date_order": cls.quote_date, "order_line": list(lines),
            **values,
        })

    def create_offer(self, order=None):
        order = order or self.make_cart(self.line())
        return self.env[OFFER]._create_from_cart_evaluation(order)

    def assert_approved(self, result, *, amount, revenue=None, cost=None, minimum=0):
        self.assertTrue(result["eligible"], result)
        self.assertEqual(result["reason_code"], "approved")
        self.assertAlmostEqual(result["approved_discount"], amount)
        self.assertGreater(result["estimated_final_revenue"], 0)
        self.assertGreaterEqual(result["estimated_final_margin_percent"], minimum)
        if revenue is not None:
            self.assertAlmostEqual(result["eligible_revenue"], revenue)
            self.assertAlmostEqual(result["estimated_final_revenue"], revenue - amount)
        if cost is not None:
            self.assertAlmostEqual(result["estimated_cost"], cost)
            self.assertAlmostEqual(result["estimated_final_profit"], result["estimated_final_revenue"] - cost)

    def assert_rejected(self, result, reason_code):
        self.assertFalse(result["eligible"])
        self.assertEqual(result["approved_discount"], 0)
        self.assertEqual(result["reason_code"], reason_code)
