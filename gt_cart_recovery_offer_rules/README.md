# Cart Recovery Offer Rules

Odoo 20 Community addon by Golok Technology. Version 20.0.1.0.0, USD 99, OPL-1. Support is available at patelyash.gokul@gmail.com.

## Configure

Assign **Cart Recovery User** for recovery record access or **Cart Recovery Manager** for rule configuration and financial evaluation access. Recovery permissions apply to all websites in the user's active permitted companies. The website filter scopes an action and does not change record authorization. Website editors or administrators also need the standard Odoo write permissions to change website settings. Managing this addon does not grant Sales access to original orders.

Open **Website → Cart Recovery → Configuration → Recovery Rules** to create a rule for a website and its company. New rules and the website switch start disabled. The switch is available in Website Settings or on the website form. Rules run in ascending sequence and then record ID. The first active rule that matches the website, minimum cart amount and category policy supplies the financial limits. A failed margin evaluation for that rule does not fall through to a looser rule.

## Estimated margin

The engine evaluates the untaxed line subtotal after standard line pricing and any supported line discount. It reads variant cost in the order company, converts the sale unit, multiplies by quantity and converts the estimated cost and rule thresholds into order currency. It uses historical rates as of the order quotation's UTC date and retains the rate context on the offer. Discount ceilings are rounded down to the actual currency increment before the engine checks margin again.

Shipping, notes, sections and down payments do not contribute to the estimate. Existing coupons or rewards, unsupported line structures, excluded categories and descendants, and missing or nonpositive costs can block the entire cart. The product gross margin estimate excludes shipping expenses, payment fees, returns, advertising, operating expenses, actual inventory valuation and accounting COGS.

An internal evaluation can record a protected draft or ineligible offer with append-only history. Changing a rule leaves the stored evaluation intact. Re-evaluation against a prior offer preserves stricter margin, percentage and fixed ceilings and cannot raise the approved amount.

## Native abandoned cart reminders

Phase 1 does not run recovery scans or mail automation. Later phases must coordinate ownership before managed websites start sending. Transfer only managed websites to the custom workflow using the native website-level reminder setting, or scope the native cron's website eligibility through a supported extension before its skip logic writes markers. Preserve unmanaged websites' standard configuration and behavior. Exclude previously handled carts using native reminder history and the custom workflow's own idempotency checks. The native marker can indicate either a queued message or a skipped cart. Custom reminder status must track queueing and delivery independently.

Local source evidence and test instructions are in `.test/`.
