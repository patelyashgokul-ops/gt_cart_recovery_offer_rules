# Cart Recovery Offer Rules

Odoo 20 Community addon by Golok Technology. Version 20.0.1.0.0, USD 99, OPL-1. Support is available at patelyash.gokul@gmail.com.

## Configure

Assign **Cart Recovery User** for recovery record access or **Cart Recovery Manager** for rule configuration and financial evaluation access. Recovery permissions apply to all websites in the user's active permitted companies. The website filter scopes an action and does not change record authorization. Website editors or administrators also need the standard Odoo write permissions to change website settings. Managing this addon does not grant Sales access to original orders.

Open **Website → Cart Recovery → Configuration → Recovery Rules** to create a rule for a website and its company. New rules and the website switch start disabled. The switch is available in Website Settings or on the website form. Active rules for the website are checked by ascending sequence and then record ID. The first rule whose minimum cart amount is met supplies the category and financial policies. A category exclusion or margin failure ends the evaluation.

## Estimated margin

The engine evaluates the untaxed line subtotal after standard line pricing and any supported line discount. It reads variant cost in the order company, converts the sale unit, multiplies by quantity and converts the estimated cost and rule thresholds into order currency. It uses historical rates as of the order quotation's UTC date and retains the rate context on the offer. Discount ceilings are rounded down to the actual currency increment before the engine checks margin again.

Shipping, notes, sections and down payments do not contribute to the estimate. Existing coupons or rewards, unsupported line structures, excluded categories and descendants, and missing or nonpositive costs can block the entire cart. The product gross margin estimate excludes shipping expenses, payment fees, returns, advertising, operating expenses, actual inventory valuation and accounting COGS.

An internal evaluation can record a protected draft or ineligible offer with append-only history. Changing a rule leaves the stored evaluation intact. Re-evaluation against a prior offer preserves stricter margin, percentage and fixed ceilings and cannot raise the approved amount.

## Native abandoned cart reminders

Recovery automation owns native cart reminders only for explicitly managed websites. Native settings, templates and the global cron are preserved. Native scheduled selection excludes managed websites before its skip markers, and native manual/template paths reject managed episodes. Episodes handed off by the custom workflow stay protected from native duplicates even after management is disabled; a verified new customer activity episode can use native recovery again. Native prior-contact markers conservatively suppress the custom sequence.

Local source evidence and test instructions are in `.test/`.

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

Phase 4 evidence, test commands, real redacted email previews and browser screenshots are under `.test/phase_04_*.md` and `.test/screenshots/phase_04/`. No final analytics dashboard, external marketing service, customer ZIP or Apps Store landing page is included.
