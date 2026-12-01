"""Exercise notification state against fictional brief results."""

import unittest

from okf_memory.notification_preview import preview, simulate_delivery


def report(minute, state="our_reply", source="P1"):
    cutoff = f"2026-11-21T10:{minute:02d}:00-08:00"
    action = {"id": "pine-action", "case": "pine", "state": state, "due_at": None,
              "sources": [{"id": source, "date": cutoff, "url": "file:///fixture/pine.txt"}]}
    return {"scope": {"adapter": "fixture", "case_ids": ["pine"]}, "case": None,
            "coverage": "complete", "requested_as_of": cutoff, "verified_through": cutoff,
            "ours": [action] if state == "our_reply" else [], "review": []}


class NotificationPreviewTests(unittest.TestCase):
    def test_mock_destination_and_unknown_receipt(self):
        first = preview(report(0))
        ref = first["new"][0]["id"]
        destination = {"id": "mock-dm", "private": True, "members": ["operator"]}
        config = {"operator": "operator", "destination": destination, "next_outcome": "unknown"}
        sent = simulate_delivery(first, config)
        self.assertEqual(sent["attempts"], [{"id": ref, "outcome": "unknown"}])
        self.assertEqual(simulate_delivery(first, config, sent)["attempts"], [])
        for invalid in ({"private": False}, {"members": ["operator", "guest"]}):
            with self.assertRaises(ValueError):
                simulate_delivery(first, {**config, "destination": {**destination, **invalid}})
        with self.assertRaises(ValueError):
            simulate_delivery(first, {**config, "destination": {**destination, "id": "different"}}, sent)
        disabled = preview(report(1), first["checkpoint"], enabled=False)
        reconciled = {**config, "observed_deliveries": [ref]}
        self.assertEqual(simulate_delivery(disabled, reconciled, sent)["receipts"], {ref: "unknown"})
        later = preview(report(3, state="closed"), first["checkpoint"])
        final = simulate_delivery(later, reconciled, sent)
        self.assertEqual(final["receipts"], {ref: "accepted"})
        self.assertEqual(final["attempts"], [])

    def test_deduplication_correction_and_closure_after_skipped_run(self):
        initial = preview(report(0))
        notice, = initial["new"]
        self.assertEqual(set(notice), {"id", "case", "source_url", "due_at"})
        duplicate = preview(report(1), initial["checkpoint"])
        self.assertEqual(duplicate["new"], [])
        revision = preview(report(3, source="P2"), duplicate["checkpoint"])
        self.assertEqual(revision["retired"], [notice["id"]])
        self.assertEqual(len(revision["new"]), 1)
        closed = preview(report(9, state="closed"), revision["checkpoint"])
        self.assertEqual(closed["retired"], [revision["new"][0]["id"]])
        self.assertEqual(closed["new"], [])
        self.assertEqual(preview(report(3), closed["checkpoint"])["status"], "already_checked")

    def test_hold_partial_ambiguous_disabled_and_nonfictional_inputs(self):
        saved = preview(report(0))["checkpoint"]
        incoming = report(1, state="closed")
        self.assertEqual(preview(incoming, saved, enabled=False)["checkpoint"], saved)
        for change in ({"coverage": "partial"}, {"review": [{"case": "pine"}]},
                       {"verified_through": None}):
            held = preview({**incoming, **change}, saved)
            self.assertEqual((held["status"], held["new"], held["retired"], held["checkpoint"]),
                             ("held", [], [], saved))
        with self.assertRaises(ValueError):
            preview({**incoming, "scope": {"adapter": "gmail-enrolled", "case_ids": ["pine"]}}, saved)
