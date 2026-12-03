from datetime import datetime

from freezegun import freeze_time
from psycopg2.errors import CheckViolation, UniqueViolation

from odoo.exceptions import AccessError
from odoo.orm.models import get_public_method
from odoo.tools import SQL

from .common import ADDON, ENGINE, EVENT, OFFER, RULE, RecoveryCase


class TestRecoverySecurity(RecoveryCase):
    @freeze_time("2025-02-06 12:00:00")
    def test_manager_evaluation_and_audit_actor(self):
        order = self.make_cart(self.line())
        offer = self.env[OFFER].with_user(self.manager)._create_from_cart_evaluation(order)
        self.assertEqual(offer.state, "draft")
        self.assertEqual(offer.approved_discount, 10)
        self.assertEqual(offer.created_at, datetime(2025, 2, 6, 12))
        self.assertEqual(offer.expires_at, datetime(2025, 2, 8, 12))
        self.assertFalse(offer.first_reminder_status)
        self.assertEqual(set(offer.event_ids.mapped("event_type")), {"evaluation", "offer_created"})
        self.assertEqual(offer.event_ids.user_id, self.manager)
        self.assertEqual(offer.event_ids.with_user(self.reader).mapped("offer_id"), offer)
        order.order_line.discount = 100
        ineligible = self.env[OFFER].with_user(self.manager)._create_from_cart_evaluation(order)
        self.assertEqual(ineligible.state, "ineligible")
        self.assertEqual(ineligible.exception_reason, "non_positive_line_revenue")
        self.assertEqual(set(ineligible.event_ids.mapped("event_type")), {"evaluation", "ineligible"})

    def test_offer_and_event_mutations_rejected(self):
        offer = self.create_offer()
        event = offer.event_ids[:1]
        for actor in (self.reader, self.manager, self.env.user):
            for method in (
                lambda: self.env[OFFER].with_user(actor).with_context(default_state="active").create({}),
                lambda: offer.with_user(actor).write({"state": "active", "approved_discount": 99}),
                lambda: offer.with_user(actor).unlink(),
                lambda: self.env[EVENT].with_user(actor).create({"event_type": "redeemed"}),
                lambda: event.with_user(actor).write({"message": "Forged"}),
                lambda: event.with_user(actor).unlink(),
            ):
                with self.assertRaises(AccessError), self.env.cr.savepoint():
                    method()
        with self.assertRaises(AccessError):
            self.env[ENGINE].with_user(self.reader)._evaluate_cart(offer.original_order_id)
        with self.assertRaises(AccessError):
            self.env[EVENT].with_user(self.reader)._append_evaluation_event(offer, "evaluation")
        public_offer = self.env[OFFER].with_user(self.manager)
        with self.assertRaises(AccessError):
            get_public_method(public_offer, "_create_from_cart_evaluation")
        get_public_method(public_offer, "write")
        imported = public_offer.load([".id", "approved_discount"], [[str(offer.id), "99"]])
        self.assertFalse(imported["ids"])
        self.assertEqual(imported["messages"][0]["type"], "error")
        self.assertEqual(offer.approved_discount, 10)

    def test_financial_fields_read_export_and_aggregate(self):
        offer = self.create_offer()
        reader_offer = offer.with_user(self.reader)
        exporter = self.make_user(
            "recovery-export-reader", f"{ADDON}.group_recovery_user,base.group_allow_export",
        )
        exportable_offer = offer.with_user(exporter)
        self.assertEqual(exportable_offer.export_data(["reference"])["datas"], [[offer.reference]])
        self.assertEqual(reader_offer.read(["reference"])[0]["reference"], offer.reference)
        self.assertNotIn("estimated_cost", reader_offer.fields_get())
        self.assertNotIn("minimum_margin_percent", self.rule.with_user(self.reader).fields_get())
        for operation in (
            lambda: reader_offer.read(["estimated_cost"]),
            lambda: exportable_offer.export_data(["estimated_cost"]),
            lambda: offer.event_ids.with_user(exporter).export_data(["offer_id/estimated_cost"]),
            lambda: reader_offer.read_group([], [], ["estimated_cost:sum"]),
            lambda: reader_offer.search([("estimated_cost", ">", 0)]),
            lambda: self.rule.with_user(self.reader).write({"minimum_margin_percent": 0}),
        ):
            with self.assertRaises(AccessError), self.env.cr.savepoint():
                operation()
        self.assertEqual(offer.with_user(self.manager).read(["estimated_cost"])[0]["estimated_cost"], 60)
        self.rule.with_user(self.manager).write({"minimum_margin_percent": 25})
        self.assertEqual(self.rule.minimum_margin_percent, 25)

    def test_public_and_portal_have_no_general_access(self):
        offer = self.create_offer()
        portal = self.make_user("recovery-portal", "base.group_portal")
        for actor in (self.website.user_id, portal):
            for model in (RULE, OFFER, EVENT):
                with self.assertRaises(AccessError):
                    self.env[model].with_user(actor).search([])

    def test_database_enforces_single_active_offer_and_terminal_protection(self):
        order = self.make_cart(self.line())
        first, second = self.create_offer(order), self.create_offer(order)
        # Seed lifecycle states through SQL to exercise the database object independently
        # of the Phase 1 ORM, which offers no activation or redemption operation.
        self.env.flush_all()
        self.env.cr.execute(SQL("UPDATE gt_cart_recovery_offer SET state = 'active' WHERE id = %s", first.id))
        with self.assertRaises(CheckViolation), self.env.cr.savepoint():
            self.env.cr.execute(SQL("UPDATE gt_cart_recovery_offer SET approved_discount = 999 WHERE id = %s", first.id))
        with self.assertRaises(UniqueViolation), self.env.cr.savepoint():
            self.env.cr.execute(SQL("UPDATE gt_cart_recovery_offer SET state = 'active' WHERE id = %s", second.id))
        self.env.cr.execute(SQL("UPDATE gt_cart_recovery_offer SET state = 'redeemed' WHERE id = %s", first.id))
        first.invalidate_recordset(["state"])
        self.assertEqual(first.state, "redeemed")
        with self.assertRaises(AccessError):
            first.with_user(self.manager).write({"state": "active"})
        with self.assertRaises(AccessError):
            first.sudo().unlink()
        self.env.cr.execute(SQL("UPDATE gt_cart_recovery_offer SET state = 'active' WHERE id = %s", second.id))
