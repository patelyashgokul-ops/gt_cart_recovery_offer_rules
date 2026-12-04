# Cart Recovery Offer Rules

Recover identifiable abandoned website carts with personal, time-limited offers
while protecting a configured minimum **estimated gross product margin**.
Website-specific rules, controlled reminders, checkout validation and recovery
analytics help stores follow up consistently and review completed outcomes.
No conversion, profit or delivery result is guaranteed.

Read [Troubleshooting and safe maintenance](TROUBLESHOOTING.md) for support,
upgrade and mandatory pre-uninstall settlement instructions, and [the repeatable
demonstration](DEMO.md) for a safe customer walkthrough.

Odoo 20 Community addon by Golok Technology. Version 20.0.1.0.0, USD 99, OPL-1. Support is available at patelyash.gokul@gmail.com.

## Installation prerequisites

Install on Odoo 20 Community with `website_sale_loyalty` and its standard Community dependencies. Add this directory's parent to `addons_path`, refresh Apps, and install Cart Recovery Offer Rules. Configure the website's company, product costs, currencies, sales units, outgoing mail and supported checkout/payment methods. Installation and demo loading do not enable customer communication.

## Safe setup checklist

1. Select the intended website and verify its company. Enable recovery evaluation while leaving automation and automatic customer emails disabled.
2. Create and activate its recovery rule under Cart Recovery > Configuration for safe manual testing.
3. Set minimum gross product margin and percentage/fixed discount ceilings. Margin is `(revenue - cost) / revenue`, rather than markup on cost.
4. Set abandonment delay and offer validity. Expiry is enforced before cron runs.
5. Optionally enable the second reminder and its delay after successful first outgoing processing.
6. Review explicit communication permissions, opt-outs, native reminder ownership, sender identity and outgoing mail setup.
7. Use Evaluate Website Cart on a synthetic cart. Review estimated cost and maximum safe discount. For revenue 200, cost 150 and minimum margin 20%, the safe discount is 12.50.
8. An authorized manager explicitly enables recovery automation, then automatic emails, on the website only after this review. Use isolated SMTP and test payment providers during testing.

## Dashboard and reporting

Cart Recovery > Dashboard provides authorized activity, offer-cohort conversion and current operations. Choose a date range, company, website, rule or currency, then Refresh. Dates use the user's timezone; database boundaries use inclusive UTC start and exclusive UTC end. Last 30 Days includes today and the previous 29 local calendar days. Custom ranges are limited to 367 days.

Conversion divides redeemed offers from the selected issue cohort by offers issued in that cohort; no issued offers displays N/A. Purchase activity uses the redemption date independently of issuance date. The cohort path chart shows independent application, email and purchase paths; purchases do not require a sent email. It does not demonstrate sales caused by an email.

Recovered revenue, used discount and estimated gross product profit use finalized checkout/redemption snapshots. Financial totals remain separate by order currency; no current exchange conversion occurs. Gross margin is total estimated profit divided by total recovered product revenue. Margin-specific discount reduction compares the originally requested discount, after percentage/fixed caps, with issued approval. Fixed-cap reduction is shown separately. Neither is guaranteed incremental profit or realized savings.

Missing finalized snapshots are excluded from financial sums and counted as incomplete. Historical issue dates use activation audit evidence. Abandonment episode statistics begin with Phase 5 instrumentation; older events lacking episode evidence are incomplete and are not reconstructed from mutable current carts. Rule names are preserved on newly issued offers. Earlier issued records may lack a rule-name snapshot.

Recovery activity includes originally successful orders subsequently cancelled; cancellations are separately counted. Offers remain redeemed. Reports do not calculate net revenue after returns/refunds or accounting profit. Shipping, payment fees and operating costs are excluded.

The Reporting menu uses native list, graph and pivot views and authorized Odoo exports. Recovery Performance requires one selected order currency, defaulting to the current company's currency. Currency is a hard domain in the opened report. Group by website or the preserved issued rule name to compare activity. Do not combine exported amounts with different currencies. Recovery Users receive operational information; Recovery Managers receive protected cost and profit fields. Standard Sales permissions are independently required to open original/recovered sale orders.

Recovery reports block access-proof digests and nested outgoing mail payload exports. A recovered record with missing finalized snapshots cannot export recovery amounts as zero: filter to Financial Complete records for monetary exports and review completeness status separately. The offer form displays an incomplete-data notice in place of unknown amounts. The status chart separates unavailable rights and unresolved payment reconciliation from valid active offers. Normal expiry remains audit history and does not by itself create an actionable exception.

## Exception review and troubleshooting

The exception desk replaces the earlier broad ineligible-offer filter with deduplicated actionable cases. Managers can assign another authorized manager, mark a case Under Review, open linked records, revalidate the offer/cart, retry a known failed reminder through the existing eligibility checks, and resolve with a written review reason. Resolution acknowledges review and preserves history; it does not certify a technical fix, change payment completion, bypass minimum margin, reopen expiry or override consent. A recurring condition after resolution creates a new case.

For missing costs, correct the company-specific product cost and revalidate. For changed carts, inspect the original cart and generate only through normal eligibility rules. For mail failures, correct sender/recipient configuration and use the existing safe retry action. An uncertain outgoing result is not blindly retried. For payment reconciliation, inspect standard payment evidence and the offer's reservation details; acknowledgement cannot force redemption. No automatic external refund is implemented.

Automation status uses native scheduler completion/failure evidence. Not Yet Run means no recorded scheduled completion; manual processing is not a scheduled run. Website settings and its last processed cart timestamp are separate evidence. Scheduling enabled alone does not prove operational success. This is recorded execution evidence, not continuous monitoring.

External email delivery and inbox acceptance are not guaranteed. Email handed to an external server cannot reliably be recalled. Unsupported checkout or reward configurations fail safely. Website, communication policy, sender and payment configuration remain the customer's responsibility. No legal compliance certification is implied. Contact patelyash.gokul@gmail.com with the safe offer reference, website, symptom and exception explanation; do not send personal recovery credentials or full credential-bearing email payloads.

## Configure

Assign **Cart Recovery User** for recovery record access or **Cart Recovery Manager** for rule configuration and financial evaluation access. Recovery permissions apply to all websites in the user's active permitted companies. The website filter scopes an action and does not change record authorization. Website editors or administrators also need the standard Odoo write permissions to change website settings. Managing this addon does not grant Sales access to original orders.

Open **Website → Cart Recovery → Configuration → Recovery Rules** to create a rule for a website and its company. New rules and the website switch start disabled. The switch is available in Website Settings or on the website form. Active rules for the website are checked by ascending sequence and then record ID. The first rule whose minimum cart amount is met supplies the category and financial policies. A category exclusion or margin failure ends the evaluation.

## Estimated margin

The engine evaluates the untaxed line subtotal after standard line pricing and any supported line discount. It reads variant cost in the order company, converts the sale unit, multiplies by quantity and converts estimated cost and rule thresholds into order currency. The production issuance/revalidation service uses verified rates as of the current UTC date and retains that context; the standalone evaluation interface preserves its quotation-date default for compatibility. Reports use the frozen order-currency snapshots without applying another exchange rate. Discount ceilings are rounded down to the actual currency increment before the engine checks margin again.

For eligible untaxed revenue R, estimated product cost C and minimum margin fraction m, the safe discount ceiling is `max(0, R - C / (1 - m))`. Approval also respects the requested amount, percentage ceiling and enabled fixed cap. With R = 200, C = 150 and m = 0.20, the safe ceiling is 12.50 even when the requested 15% discount is 30.

Shipping, notes, sections and down payments do not contribute to the estimate. Existing coupons or rewards, unsupported line structures, excluded categories and descendants, and missing or nonpositive costs can block the entire cart. The product gross margin estimate excludes shipping expenses, payment fees, returns, advertising, operating expenses, actual inventory valuation and accounting COGS.

An internal evaluation can record a protected draft or ineligible offer with append-only history. Changing a rule leaves the stored evaluation intact. Re-evaluation against a prior offer preserves stricter margin, percentage and fixed ceilings and cannot raise the approved amount.

## Native abandoned cart reminders

Recovery automation owns native cart reminders only for explicitly managed websites. Native settings, templates and the global cron are preserved. Native scheduled selection excludes managed websites before its skip markers, and native manual/template paths reject managed episodes. Episodes handed off by the custom workflow stay protected from native duplicates even after management is disabled; a verified new customer activity episode can use native recovery again. Native prior-contact markers conservatively suppress the custom sequence.

Development evidence and automated tests are retained separately by the publisher.

## Phase 2 internal evaluation (historical scope)

Recovery Managers with standard Sales access can open **Website > Cart Recovery > Evaluate Website Cart**. Preview shows the selected rule and financial limits without creating an offer. Generate rechecks the cart under a transaction lock and creates or returns an approved backend offer. This describes the Phase 2 foundation; personal redemption and automation are now implemented in Phases 3 and 4.

Phase 2 service evaluation uses current UTC-date verified exchange rates and retains the conversion context. The standalone Phase 1 margin-engine interface retains its quotation-date default for backward compatibility. Existing offers preserve stricter original limits during revalidation.

Abandonment uses a dedicated activity timestamp. New carts start at creation; legacy carts without a reliable timestamp receive a conservative observation baseline on upgrade. Verified customer cart mutations and checkout interaction update activity. Internal recovery processing does not reset it. A new episode requires a subsequent verified customer interaction and another full abandonment period.

## Phase 3 personal redemption

The addon now implements personal credentials, a customer landing page, CSRF-protected acceptance, explicit cart switching, standard managed loyalty allocations, exact untaxed discount/margin verification, protected checkout snapshots, payment associations and idempotent redemption. Credentials are issued only by private controlled delivery/test code; automated email delivery uses the separate Phase 4 activation controls. Original financial snapshots cannot be edited.

Phase 3 now supports native PayPal preparation and verified asynchronous completion through a committed reservation and a separate CSRF-protected provider-preparation step. Native provider requests run in a fresh read-only transaction; inspected native writes are persisted after network work. Native Pay on Invoice and explicit authorized manager offline confirmation are supported without inventing cash receipt. Saved-token/vault, Wire Transfer and unaudited gateways are unavailable for recovery carts. Ordinary checkout retains native behavior. Full regression, independent concurrency, coupon HTTP isolation and a real native Demo browser purchase passed. Automated reminders and delivery are documented below. See `.test/phase_03_payment_flow.md` and `.test/phase_03_test_results.md`.

## Phase 4 automation and communication

On the selected website, enable recovery rules, review the activation summary, then enable recovery automation. Automatic customer emails have a separate switch and default to disabled. Save automation before enabling email delivery in Website Settings. Both activation timestamps exclude earlier customer activity, including after re-enabling; historical carts remain available for manager evaluation. Turning off management or email cancels pending custom messages. Existing audit and offer history remain intact.

Record explicit website/company/recipient permission under Cart Recovery > Configuration > Communication Permissions, including the permission source, date and scope. Abandonment alone never grants permission. Without matching evidence, reminders are suppressed. Standard Community mail.blacklist is checked at every queue, retry and handoff. The email preference link requires a confirmation POST and withdraws only this store's permission. Store owners must determine and document the applicable communication basis and maintain evidence; this module makes no universal legal compliance claim.

Configure a trusted absolute website domain and the company's sender email and standard alias/outgoing-server configuration. Use HTTPS in production. The company alias domain is attached to each mail, and native Odoo chooses SMTP servers using its sender configuration. Customer language, store name and order currency are preserved. Raw recovery credentials exist only briefly during rendering and in the restricted, unposted mail payload. Successful/suppressed payloads are deleted; failed or uncertain payloads are purged at communication expiry. Reverse proxies, APM and access logs must redact both recovery and opt-out bearer paths and native cart access_token parameters.

Three native scheduled actions run bounded batches of up to 100: detection every 15 minutes, reminder scheduling/reconciliation every 5 minutes, expiry/payment reconciliation every 15 minutes. Indexed next-work timestamps give later records a turn. Financial approval and cart eligibility reuse the existing services. The first reminder is due at eligible detection after the configured abandonment delay. The optional second is due at the first successful outgoing timestamp plus its snapshotted delay; it retains the original discount and expiry. A due time at or after expiry is suppressed. No third reminder exists. Explicitly enabled no-discount communication has the same episode uniqueness and a fixed validity window; it creates no coupon or offer and never changes order totals.

Recovery Reminders separates pending, queued, sent, failed, uncertain, cancelled and suppressed. Sent means native outgoing SMTP processing succeeded, not confirmed inbox delivery. The native mail queue alone owns transport; recovery owns only pre-submission connection-failure retries (15 minutes, 60 minutes, 4 hours; three after the initial attempt). Retries reuse the same mail and logical reminder. Other failures require review. A durable handoff claim is committed before SMTP and releases business locks; a crash leaves an uncertain result, never an automatic resubmission. Independent simultaneous-transaction tests cover reminder insertion, queueing, handoff, purchase and expiry. Database uniqueness cannot provide exactly-once SMTP delivery. A message already handed off before purchase cannot reliably be recalled.

Purchase confirmation suppresses pending communication and closes unused incentives without counting redemption. Existing protected payment reservations preserve the agreed amount through expiry and late verified completion. Absolute expiry remains enforced at server-side redemption even before cron. Unused managed rewards are removed only from safe editable carts; confirmed financial and loyalty evidence is retained.

The customer package includes a recovery dashboard, customer documentation and
an Apps description. Publisher review and release verification are separate from
installation; no external marketing platform or automatic publication is included.

## Maintenance and uninstall

See TROUBLESHOOTING.md before upgrading or removing the application. Stop HTTP,
cron and mail workers and back up the database/filestore. Uninstall is blocked
while recovery payments are unsettled or delivery handoffs are uncertain. Managed
mail payloads and credentials are purged; editable cart rewards are removed;
managed coupons are rotated and archived. Standard confirmed sales and payment
evidence remain, with archived native loyalty references. Custom history,
configuration and analytics do not survive uninstall or return on reinstall.
