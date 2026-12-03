from decimal import Decimal

from odoo import Command

from .common import RecoveryCase


class TestMarginEngine(RecoveryCase):
    def test_reference_vectors(self):
        calculate = self.engine._calculate
        result = calculate(200, 150, 20, 30, 20, .01)
        self.assert_approved(result, amount=12.50, revenue=200, cost=150, minimum=20)
        self.assertEqual(result["maximum_safe_discount"], 12.50)
        self.assertEqual(result["estimated_final_margin_percent"], 20)
        result = calculate(100, 60, 25, 10, 20, .01)
        self.assert_approved(result, amount=10, revenue=100, cost=60, minimum=25)
        self.assertEqual(result["maximum_safe_discount"], 20)
        self.assert_rejected(calculate(100, 90, 20, 10, 20, .01), "below_minimum_margin")
        self.assert_rejected(calculate(100, 80, 20, 10, 20, .01), "no_discount_available")
        self.assert_approved(calculate(200, 100, 20, 30, 20, .01, fixed_discount_cap=5), amount=5)

    def test_fail_closed_inputs_and_fixed_cap_zero(self):
        cases = [
            (0, 1, 20, 10, 10, "non_positive_revenue"),
            (-10, 1, 20, 10, 10, "non_positive_revenue"),
            (float("inf"), 1, 20, 10, 10, "invalid_revenue"),
            (100, None, 20, 10, 10, "missing_cost"),
            (100, float("nan"), 20, 10, 10, "missing_cost"),
            (100, 0, 20, 10, 10, "invalid_cost"),
            (100, -1, 20, 10, 10, "invalid_cost"),
            (100, 50, 100, 10, 10, "invalid_configuration"),
            (100, 50, -1, 10, 10, "invalid_configuration"),
            (100, 50, 20, 10, -1, "invalid_configuration"),
            (100, 50, 20, float("inf"), 10, "invalid_configuration"),
        ]
        for revenue, cost, minimum, requested, cap, reason in cases:
            with self.subTest(reason=reason, revenue=revenue, cost=cost):
                self.assert_rejected(self.engine._calculate(revenue, cost, minimum, requested, cap, .01), reason)
        self.assert_approved(self.engine._calculate(100, 50, 20, 10, 15, .01), amount=10)
        self.assert_rejected(
            self.engine._calculate(100, 50, 20, 10, 15, .01, fixed_discount_cap=0),
            "no_discount_available",
        )

    def test_currency_rounding_boundaries(self):
        for increment, expected in ((1, 12), (.001, 12.498), (.05, 12.45)):
            with self.subTest(increment=increment):
                result = self.engine._calculate(200, "150.001", 20, 30, 20, increment)
                self.assert_approved(result, amount=expected, minimum=20)
        self.assertEqual(self.engine._calculate(100, "70.004", 20, 99, 60, .01)["approved_discount"], 12.49)
        self.assertEqual(self.engine._calculate(100, 30, 20, 50, 60, .05, fixed_discount_cap="4.99")["approved_discount"], 4.95)

    def test_cart_rounding_increments_from_order_currency(self):
        self.product.standard_price = 150.001
        self.rule.maximum_discount_percent = 20
        for code, increment, places, expected in (
            ("XCR", 1, 0, 12), ("XCS", .001, 3, 12.498), ("XCT", .05, 2, 12.45),
        ):
            with self.subTest(increment=increment):
                currency = self.make_currency(code=code, rounding=increment, rate=1)
                self.assertEqual(currency.decimal_places, places)
                order = self.make_cart(self.line(price=200), currency=currency)
                self.assert_approved(self.engine._evaluate_cart(order), amount=expected, minimum=20)
                self.assertEqual(self.create_offer(order).approved_discount, expected)

    def test_positive_discount_invariant(self):
        for increment in ("1", ".01", ".001", ".05"):
            for revenue in ("19.99", "100", "201.25"):
                for cost in ("1", "15.43", "79.995", "100"):
                    for minimum in ("0", "20", "33.33", "95"):
                        result = self.engine._calculate(revenue, cost, minimum, "22.63", 30, increment)
                        if result["approved_discount"]:
                            discount = Decimal(str(result["approved_discount"]))
                            remaining = Decimal(revenue) - discount
                            self.assertEqual(discount % Decimal(increment), 0)
                            self.assertGreater(remaining, 0)
                            self.assertGreaterEqual(remaining - Decimal(cost), remaining * Decimal(minimum) / 100)
                        else:
                            self.assertFalse(result["eligible"])

    def test_actual_line_discount_multiple_products_shipping_and_notes(self):
        other = self.make_product(cost=10)
        order = self.make_cart(
            self.line(price=125, discount=20),
            self.line(other, price=80, quantity=2),
            self.line(price=44, is_delivery=True),
            self.line(price=99, is_downpayment=True),
            Command.create({"display_type": "line_note", "name": "Test note"}),
            Command.create({"display_type": "line_section", "name": "Test section"}),
        )
        self.assert_approved(self.engine._evaluate_cart(order), amount=26, revenue=260, cost=80, minimum=20)

    def test_variant_cost_and_sale_uom(self):
        attribute = self.env["product.attribute"].create({"name": "Recovery Test Color"})
        values = self.env["product.attribute.value"].create([
            {"name": "Red", "attribute_id": attribute.id},
            {"name": "Blue", "attribute_id": attribute.id},
        ])
        pack = self.make_uom()
        template = self.env["product.template"].create({
            "name": "Recovery Test Variants", "taxes_id": [Command.clear()],
            "uom_id": self.unit.id, "uom_ids": [Command.link(pack.id)],
            "attribute_line_ids": [Command.create({
                "attribute_id": attribute.id, "value_ids": [Command.set(values.ids)],
            })],
        })
        first, second = template.product_variant_ids.sorted("id")
        first.standard_price = 10
        second.standard_price = 25
        order = self.make_cart(self.line(second, price=100, product_uom_id=pack.id))
        self.assertEqual(order.order_line.product_uom_id, pack)
        self.assert_approved(self.engine._evaluate_cart(order), amount=10, revenue=100, cost=50)

    def test_foreign_currency_rate_and_converted_fixed_limit(self):
        currency = self.make_currency(rate=2)
        self.rule.write({"maximum_discount_amount_enabled": True, "maximum_discount_amount": 5})
        order = self.make_cart(self.line(price=200), currency=currency)
        result = self.engine._evaluate_cart(order)
        self.assert_approved(result, amount=10, revenue=200, cost=120)
        self.assertEqual(result["rate_context"]["date"], "2025-02-05")
        self.assertEqual(result["rate_context"]["target_rate_date"], "2025-02-05")
        self.assertAlmostEqual(result["rate_context"]["multiplier"], 2)
        self.assertEqual(self.create_offer(order).rate_context, result["rate_context"])

    def test_currency_without_historical_rate(self):
        currency = self.make_currency()
        order = self.make_cart(self.line(price=200), currency=currency)
        self.assert_rejected(self.engine._evaluate_cart(order), "invalid_currency")
        self.env["res.currency.rate"].create({
            "name": "2025-02-06", "rate": 2, "currency_id": currency.id,
            "company_id": self.company.id,
        })
        self.assert_rejected(self.engine._evaluate_cart(order), "invalid_currency")

    def test_excluded_product_category_and_descendant(self):
        parent = self.env["product.category"].create({"name": "Excluded Parent"})
        child = self.env["product.category"].create({"name": "Excluded Child", "parent_id": parent.id})
        self.rule.excluded_category_ids = parent
        self.make_rule(active=True, sequence=100)
        for category in (parent, child):
            excluded = self.make_product(cost=12, categ_id=category.id)
            order = self.make_cart(self.line(), self.line(excluded))
            self.assert_rejected(self.engine._evaluate_cart(order), "excluded_category")

    def test_existing_reward_and_order_discount(self):
        program = self.env["loyalty.program"].create({
            "name": "Existing Promotion", "program_type": "promotion",
            "reward_ids": [Command.create({
                "reward_type": "product", "reward_product_id": self.product.id, "reward_product_qty": 1,
            })],
        })
        order = self.make_cart(self.line(), self.line(price=0, reward_id=program.reward_ids.id))
        self.assertTrue(order.order_line.filtered("is_reward_line"))
        self.assert_rejected(self.engine._evaluate_cart(order), "existing_promotion")
        coupon = self.env["loyalty.card"].create({"program_id": program.id})
        order = self.make_cart(self.line(), applied_coupon_ids=[Command.link(coupon.id)])
        self.assert_rejected(self.engine._evaluate_cart(order), "existing_promotion")
        discount = self.make_product(cost=1)
        self.company.sale_discount_product_id = discount
        order = self.make_cart(self.line(), self.line(discount, price=-10))
        self.assert_rejected(self.engine._evaluate_cart(order), "existing_promotion")
        self.assertEqual(len(order.order_line), 2)

    def test_invalid_cart_data(self):
        cases = [
            ((), "empty_cart"),
            ((self.line(discount=100),), "non_positive_line_revenue"),
            ((self.line(price=-5),), "non_positive_line_revenue"),
            ((self.line(quantity=-1),), "invalid_quantity"),
            ((self.line(self.make_product(cost=0)),), "missing_cost"),
        ]
        for lines, code in cases:
            self.assert_rejected(self.engine._evaluate_cart(self.make_cart(*lines)), code)
        public_cart = self.make_cart(self.line(), partner_id=self.website.user_id.partner_id.id)
        self.assert_rejected(self.engine._evaluate_cart(public_cart), "missing_customer")
        no_website = self.make_cart(self.line(), website_id=False)
        self.assert_rejected(self.engine._evaluate_cart(no_website), "missing_website_company")
