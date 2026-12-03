import hashlib
import json
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from odoo import api, fields, models
from odoo.exceptions import AccessError

from .recovery_rule import MANAGER


def _number(value):
    if isinstance(value, Fraction):
        return value
    if value is None or isinstance(value, bool):
        raise ValueError("Expected a number")
    number = Decimal(str(value))
    if not number.is_finite() or (number and not Decimal("1e-100") <= abs(number) <= Decimal("1e100")):
        raise ValueError("Number is outside the supported calculation range")
    return Fraction(number)


def _floor_currency(amount, increment):
    return (max(amount, 0) // increment) * increment


class RecoveryMarginEngine(models.AbstractModel):
    _name = "gt.cart.recovery.margin.engine"
    _description = "Cart Recovery Margin Engine"

    @api.model
    def _result(self, reason_code, reason_message, **values):
        return {
            "eligible": reason_code == "approved",
            "reason_code": reason_code,
            "reason_message": reason_message,
            "eligible_revenue": 0.0,
            "estimated_cost": 0.0,
            "original_gross_profit": 0.0,
            "original_margin_percent": 0.0,
            "maximum_safe_discount": 0.0,
            "requested_discount": 0.0,
            "percentage_discount_cap": 0.0,
            "fixed_discount_cap": None,
            "approved_discount": 0.0,
            "estimated_final_revenue": 0.0,
            "estimated_final_profit": 0.0,
            "estimated_final_margin_percent": 0.0,
            **{key: float(value) if isinstance(value, Fraction) else value for key, value in values.items()},
        }

    @api.model
    def _calculate(self, revenue, cost, minimum_margin_percent, requested_discount,
                   maximum_discount_percent, currency_rounding, *, fixed_discount_cap=None,
                   zero_cost_verified=False):
        try:
            revenue = _number(revenue)
        except (ValueError, InvalidOperation):
            return self._result("invalid_revenue", self.env._("Eligible revenue must be a finite number."))
        if revenue <= 0:
            return self._result("non_positive_revenue", self.env._("Eligible revenue must be positive."),
                                eligible_revenue=revenue)
        try:
            cost = _number(cost)
        except (ValueError, InvalidOperation):
            return self._result("missing_cost", self.env._("A valid estimated product cost is required."),
                                eligible_revenue=revenue)
        if cost < 0 or (not cost and not zero_cost_verified):
            return self._result("invalid_cost", self.env._("Estimated product cost has no valid cost basis."),
                                eligible_revenue=revenue)
        try:
            minimum = _number(minimum_margin_percent) / 100
            percentage = _number(maximum_discount_percent) / 100
            requested = _number(requested_discount)
            increment = _number(currency_rounding)
            fixed = None if fixed_discount_cap is None else _number(fixed_discount_cap)
            if not (0 <= minimum < 1 and 0 <= percentage < 1 and increment > 0
                    and requested >= 0 and (fixed is None or fixed >= 0)):
                raise ValueError("Invalid discount configuration")
        except (ValueError, InvalidOperation):
            return self._result("invalid_configuration", self.env._("Invalid margin, discount or currency configuration."),
                                eligible_revenue=revenue, estimated_cost=cost)

        # Fractions preserve exact decimal input and avoid upward error at the margin boundary.
        profit = revenue - cost
        safe = _floor_currency(revenue - cost / (1 - minimum), increment)
        percentage_cap = revenue * percentage
        snapshot = dict(
            eligible_revenue=revenue, estimated_cost=cost, original_gross_profit=profit,
            original_margin_percent=profit / revenue * 100, maximum_safe_discount=safe,
            requested_discount=requested, percentage_discount_cap=percentage_cap, fixed_discount_cap=fixed,
            estimated_final_revenue=revenue, estimated_final_profit=profit,
            estimated_final_margin_percent=profit / revenue * 100,
        )
        if profit < revenue * minimum:
            return self._result("below_minimum_margin", self.env._("Original margin is below the required minimum."), **snapshot)

        caps = [safe, requested, percentage_cap]
        if fixed is not None:
            caps.append(fixed)
        approved = _floor_currency(min(caps), increment)
        final_revenue = revenue - approved
        final_profit = final_revenue - cost
        if not approved or final_revenue <= 0 or final_profit < final_revenue * minimum:
            return self._result("no_discount_available", self.env._("No positive discount fits the margin and discount limits."), **snapshot)
        if _number(float(approved)) != approved:
            return self._result("unsupported_currency_precision", self.env._("The discount cannot be stored at the required currency precision."), **snapshot)
        return self._result("approved", self.env._("The discount satisfies the estimated margin and configured limits."), **(snapshot | {
            "approved_discount": approved, "estimated_final_revenue": final_revenue,
            "estimated_final_profit": final_profit,
            "estimated_final_margin_percent": final_profit / final_revenue * 100,
        }))

    @api.model
    def _check_actor(self, order):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError(self.env._("Only cart recovery managers can evaluate financial results."))
        order.with_env(self.env).check_access("read")
        if order.company_id and order.company_id not in self.env.companies:
            raise AccessError(self.env._("The cart company is outside your active companies."))

    @api.model
    def _cart_context(self, order):
        if not order.website_id or not order.company_id or order.website_id.company_id != order.company_id:
            return self._result("missing_website_company", self.env._("The cart requires a website in its company."))
        if order.state != "draft":
            return self._result("not_draft_cart", self.env._("The website order is no longer a draft cart."))
        if not order.partner_id or order.partner_id == order.website_id.user_id.partner_id:
            return self._result("missing_customer", self.env._("The cart has no identified customer."))
        if not order.currency_id or not order.date_order:
            return self._result("invalid_currency", self.env._("The cart requires a currency and quotation date."))
        return None

    @api.model
    def _rate_context(self, order, rate_date=None):
        company = order.company_id
        base = company.currency_id
        target = order.currency_id
        rate_date = rate_date or fields.Datetime.to_datetime(order.date_order).date()
        # Odoo 20 selects rates strictly before the lookup date. Include the UTC quotation day.
        cutoff = fields.Date.add(rate_date, days=1)
        source_date = target_date = None
        rate_ratio = Fraction(1)
        if base != target:
            rates = (base | target)._get_rates(company, cutoff)
            source_rate, source_date = rates[base.id]
            target_rate, target_date = rates[target.id]
            if (not target_date or target_date > rate_date or
                    (source_date and source_date > rate_date) or
                    min(_number(source_rate), _number(target_rate)) <= 0):
                raise ValueError("No historical exchange rate")
            rate_ratio = _number(target_rate) / _number(source_rate)
        multiplier = _number(base._convert(1, target, company, cutoff, round=False))
        if multiplier <= 0:
            raise ValueError("Invalid exchange rate")
        # Guard against float conversion favoring a discount at the currency boundary.
        cost_multiplier = max(multiplier, rate_ratio)
        limit_multiplier = min(multiplier, rate_ratio)
        return cost_multiplier, limit_multiplier, {
            "date": str(rate_date), "lookup_date": str(cutoff), "company_id": company.id,
            "rate_company_id": company.root_id.id,
            "source_currency_id": base.id, "target_currency_id": target.id,
            "source_rate_date": str(source_date) if source_date else None,
            "target_rate_date": str(target_date) if target_date else None,
            "multiplier": float(multiplier),
            "cost_multiplier": str(cost_multiplier), "limit_multiplier": str(limit_multiplier),
        }

    @api.model
    def _cart_amounts(self, order, rate_date=None):
        lines = order.order_line - order._recovery_managed_lines()
        if ((order.applied_coupon_ids - order._recovery_offer().managed_coupon_id) or order.code_enabled_rule_ids or order.coupon_point_ids
                or lines.filtered(lambda line: line.is_reward_line or line.coupon_id or line._is_discount_line())):
            return self._result("existing_promotion", self.env._("The cart already has a coupon, reward or order-level discount."))
        products = lines.filtered(
            lambda line: line.display_type not in ("line_note", "line_section", "line_subsection")
            and not line.is_delivery and not line.is_downpayment
        )
        if not products:
            return self._result("empty_cart", self.env._("The cart has no eligible product lines."))

        try:
            cost_multiplier, limit_multiplier, rate_context = self._rate_context(order, rate_date=rate_date)
        except (ValueError, InvalidOperation, OverflowError, ZeroDivisionError, KeyError):
            return self._result("invalid_currency", self.env._("A valid historical exchange rate is required."))

        revenue = cost = Fraction(0)
        fingerprint_lines = []
        for line in products.sorted("id"):
            product = line.product_id
            uom = line.product_uom_id
            if (not product or not uom or not product.uom_id or line.display_type
                    or line.combo_item_id or line.linked_line_id or product.type == "combo"):
                return self._result("unsupported_line", self.env._("The cart contains an unsupported commercial line."))
            try:
                quantity = _number(line.product_uom_qty)
                subtotal = _number(line.price_subtotal)
                line_discount = _number(line.discount)
            except (ValueError, InvalidOperation):
                return self._result("unsupported_line", self.env._("A product line contains invalid pricing or quantity."))
            if quantity <= 0:
                return self._result("invalid_quantity", self.env._("Product quantities must be positive."))
            if subtotal <= 0 or not 0 <= line_discount < 100:
                return self._result("non_positive_line_revenue", self.env._("Every eligible product line must have positive untaxed revenue and a supported discount."))
            try:
                if product.cost_currency_id != order.company_id.currency_id:
                    raise ValueError("Unexpected cost currency")
                unit_cost = _number(product.standard_price)
                source_uom = product.uom_id
                # _compute_price uses absolute factors and does not reject unrelated roots.
                if (source_uom.parent_path.split("/")[0] != uom.parent_path.split("/")[0]
                        or min(_number(source_uom.factor), _number(uom.factor), unit_cost) <= 0):
                    raise ValueError("Invalid product cost or unit")
                converted = max(
                    _number(source_uom._compute_price(float(unit_cost), uom)),
                    unit_cost * _number(uom.factor) / _number(source_uom.factor),
                )
                if converted <= 0:
                    raise ValueError("Invalid converted cost")
            except (ValueError, InvalidOperation, OverflowError, ZeroDivisionError):
                return self._result("missing_cost", self.env._("A product lacks a positive cost in the cart company or uses an unsupported unit."))
            revenue += subtotal
            cost += converted * quantity * cost_multiplier
            fingerprint_lines.append([
                line.id, product.id, uom.id, str(quantity), str(subtotal),
                str(line_discount), sorted(line.tax_ids.ids),
            ])
        fingerprint = hashlib.sha256(json.dumps([
            order.id, order.company_id.id, order.website_id.id, order.partner_id.id,
            order.currency_id.id, fingerprint_lines,
        ], separators=(",", ":")).encode()).hexdigest()
        return {
            "revenue": revenue, "cost": cost, "cost_multiplier": cost_multiplier,
            "limit_multiplier": limit_multiplier,
            "rate_context": rate_context, "cart_fingerprint": fingerprint,
            "categories": products.product_id.categ_id,
        }

    @api.model
    def _evaluate_cart(self, order, *, requested_discount=None, prior_offer=None, selected_rule=None, current_rates=False):
        """Evaluate the selected website rule. Requested discounts are untaxed order currency amounts."""
        order = order.with_env(self.env)
        order.ensure_one()
        self._check_actor(order)
        if result := self._cart_context(order):
            return result
        if not order.website_id.gt_cart_recovery_enabled:
            return self._result("website_disabled", self.env._("Cart recovery is disabled for this website."))
        order = order.with_company(order.company_id)
        amounts = self._cart_amounts(order, rate_date=fields.Date.today() if current_rates else None)
        if "reason_code" in amounts:
            return amounts
        rules = order.env["gt.cart.recovery.rule"].search([
            ("active", "=", True), ("website_id", "=", order.website_id.id),
            ("company_id", "=", order.company_id.id),
        ])
        if selected_rule:
            rules &= selected_rule
        if prior_offer:
            prior_offer = prior_offer.with_env(self.env)
            prior_offer.ensure_one()
            prior_offer.check_access("read")
            if (prior_offer.original_order_id != order or prior_offer.currency_id != order.currency_id
                    or prior_offer.customer_id != order.partner_id or prior_offer.website_id != order.website_id
                    or prior_offer.rule_currency_id != order.company_id.currency_id):
                return self._result("offer_context_changed", self.env._("The original offer no longer matches the cart context."))
            rules &= prior_offer.rule_id
        for candidate in rules:
            if amounts["revenue"] < _number(candidate.minimum_cart_amount) * amounts["limit_multiplier"]:
                continue
            if candidate.excluded_category_ids and order.env["product.category"].search_count([
                ("id", "in", amounts["categories"].ids),
                ("id", "child_of", candidate.excluded_category_ids.ids),
            ], limit=1):
                return self._result("excluded_category", self.env._("The cart contains a product category excluded by its recovery rule."))
            minimum = candidate.minimum_margin_percent
            percentage = candidate.maximum_discount_percent
            fixed = (_number(candidate.maximum_discount_amount) * amounts["limit_multiplier"]
                     if candidate.maximum_discount_amount_enabled else None)
            requested = amounts["revenue"] * _number(percentage) / 100 if requested_discount is None else requested_discount
            if prior_offer:
                minimum = max(minimum, prior_offer.minimum_margin_percent)
                percentage = min(percentage, prior_offer.maximum_discount_percent)
                if prior_offer.fixed_cap_enabled:
                    previous_fixed = _number(prior_offer.fixed_discount_cap)
                    fixed = previous_fixed if fixed is None else min(fixed, previous_fixed)
                # Also preserve the original absolute ceiling and never increase the issued amount.
                try:
                    requested = min(_number(requested), _number(prior_offer.approved_discount),
                                    _number(prior_offer.percentage_discount_cap))
                except (ValueError, InvalidOperation):
                    requested = None
            result = self._calculate(amounts["revenue"], amounts["cost"], minimum, requested,
                                     percentage, order.currency_id.rounding, fixed_discount_cap=fixed)
            return result | {
                "rule_id": candidate.id, "minimum_margin_percent": minimum,
                "maximum_discount_percent": percentage, "fixed_cap_enabled": fixed is not None,
                "cart_fingerprint": amounts["cart_fingerprint"], "rate_context": amounts["rate_context"],
            }
        return self._result("no_matching_rule", self.env._("No enabled website rule matches this cart."))
