# Troubleshooting and safe maintenance

Contact Golok Technology at patelyash.gokul@gmail.com. Include the module version,
website, company, safe record reference, time and exception reason. Never include
recovery URLs, access tokens, passwords or private payment payloads.

| Symptom | Checks and corrective action |
| --- | --- |
| Offers not generated | Enable recovery evaluation for the website; activate a matching rule; check the customer's identity/email, cart minimum, customer activity time and abandonment delay. An existing episode or active offer prevents duplicate generation. Preview in Evaluate Website Cart before enabling automation. |
| Missing product costs | Set a positive variant cost in the order company and correct sales UoM. Unverified zero cost fails closed. Verify historical currency rates. Re-evaluate; do not edit historical snapshots. |
| Insufficient margin | Review eligible untaxed product revenue, current estimated costs and the minimum margin. A cart at its minimum margin cannot receive another positive discount. Reduce requested discounts only within your authorized business policy; never bypass validation. |
| Incorrect website | Check order website/company, rule website, website domain, currency, sender and enabled settings. Company access covers all websites in that permitted company; filters do not confer access control. |
| Email not queued | Review separate automation and automatic-email switches, activation cutoff, explicit communication permission, blacklist, native prior contact, due time and pending payments. Old carts are intentionally excluded from automatic campaigns. |
| Email delivery failed | Review Recovery Reminders and the exception desk. Fix mail configuration. Known pre-submission connection failures have bounded retries on the same message. Retry only through the authorized reminder action. Uncertain delivery needs investigation; never blindly resend. Sent means outgoing processing succeeded, not inbox delivery. |
| Recovery link expired | Expiry is enforced server-side even before scheduled expiry. A later reminder does not extend the offer. Use a subsequent eligible episode; do not alter an expired offer. |
| Existing coupon conflict | Remove unsupported promotions through standard cart controls. Recovery offers do not stack with other coupons or reward structures. Never paste a private recovery coupon into the generic coupon endpoint. |
| Payment reconciliation exception | Review the native transaction, linked order, original protected amount/currency and exception. A pre-expiry reservation can complete later at its frozen amount. Resolve with the payment provider's evidence; exception acknowledgement cannot force redemption. No automatic refund exists. |
| Dashboard shows no data | Check period, company, website, rule and currency filters and access permissions. Conversion is based on issue cohorts; financial activity uses redemption dates. Incomplete historical snapshots are counted and excluded from financial sums. |

## Upgrade

Back up the database and filestore. Test the candidate on a disposable restored
copy with mail transport and real payments disabled. Retain this addon's directory
name, replace its files, restart Odoo and upgrade the module. Verify rules,
snapshots, pending mail, reservations and disabled defaults before reopening traffic.
Templates marked noupdate preserve merchant edits: review them deliberately.
Compatibility tested during development is not evidence of a previous published
commercial release. Do not assume downgrades are supported.

## Safe uninstall

Uninstall removes custom offers, rules, consent, reminders, history, exceptions
and analytics. Export required business evidence securely and back up first;
custom historical data does not survive removal. Standard sale orders and native
payment records remain. Stop HTTP, cron and mail workers and use an exclusive
maintenance process. Settle/cancel outstanding recovery payments, finish native
post-processing and resolve reconciliation exceptions before removal. Reconcile
all uncertain mail handoffs. The uninstall hook rejects unsettled payments and
uncertain deliveries before cleanup.

The hook purges private managed mail payloads and credential tables, removes
recovery reward lines from editable carts, rotates managed coupon codes and
archives all managed cards/programs. It preserves standard confirmed sale lines
and payment evidence, including native loyalty references. These retained archived
records are evidence and must never be reactivated or repurposed. Stop automated
delivery before maintenance; mail already handed to an external server cannot
reliably be recalled. Reinstallation creates new custom configuration and starts
with communication disabled; it does not reconstruct old custom history.

## Supported scope

Odoo 20 Community with website_sale_loyalty. Recovery checkout supports the
verified native PayPal preparation flow and Pay on Invoice; authorized backend
offline confirmation records a confirmed order, not proven cash collection.
The native Demo provider is for isolated tests only. Saved-token/vault payments,
Wire Transfer and unaudited gateways fail safely for recovery carts. Ordinary
checkout follows standard Odoo behavior. Test your taxes, currency and reward
configuration before enabling customer communication.
