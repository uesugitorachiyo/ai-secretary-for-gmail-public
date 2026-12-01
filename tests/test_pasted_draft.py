"""Reply draft from a pasted Slack line (M6b), with a simulated sheet, mail read and draft route."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from okf_memory.mail_reader import BriefConfig, BriefConfigError, MailUnavailable
from okf_memory.pasted_draft import draft_from_line, draft_recipients
from okf_memory.secretary_sheet import SecretarySheet, SheetError
from tests.test_secretary_sheet import NOW, SHEET, FakeSheets, todo_row

ACCOUNT = "desk@example.test"
R = {name: (name * 24)[:24] for name in "abcdef"}


def report(ours=1, coverage="complete", review=()):
    actions = [{"id": f"act{i}", "case": "cedar", "action": "Confirm who attends",
                "sources": [{"id": "abc123", "date": "2026-11-22T16:45:00Z", "url": "u", "verification": "verified"}]}
               for i in range(ours)]
    return {"coverage": coverage, "review": list(review), "verified_through": "2026-11-22T16:00:00Z",
            "ours": actions, "theirs": [], "corrections": []}


class PastedDraftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "base.json"
        self.path.write_text(json.dumps({
            "adapter": "gmail-enrolled", "account": ACCOUNT, "allow_gmail_to_agent": True,
            "thread_ids": ["ffff0000"], "enrolled_threads": ["ffff0000"], "thread_expansion": "enrolled",
            "cases": {"placeholder": {"name": "Placeholder", "threads": ["ffff0000"]}},
            "draft_recipients": {"cedar": {"to": "client@example.test", "label": "Case/Cedar"}}}))
        self.base = BriefConfig.load(self.path)
        self.recipients = draft_recipients(self.path)
        self.ws = FakeSheets([
            todo_row(R["a"], "cedar", "reply_needed", "review", "2026-11-22T16:40:00Z", "aaaa0001"),
            todo_row(R["b"], "cedar", "reply_needed", "review", "2026-11-22T16:45:00Z", "aaaa0001"),
            todo_row(R["c"], "cedar", "reply_needed", "closed", "2026-11-20T10:00:00Z", "cccc0001"),
            todo_row(R["d"], "willow", "reply_needed", "open", "2026-11-21T10:00:00Z", "dddd0001"),
        ])
        self.calls = []
        self.gmail_labels = {"aaaa0001": {"Case/Cedar", "INBOX"}}
        self.label_reads = []

    def thread_labels(self, thread):
        self.label_reads.append(thread)
        return self.gmail_labels.get(thread, set())

    def build(self, config, as_of, case, include, name):
        self.calls.append(("build", config))
        return self.result

    def save(self, config, case, rep, preview, body, nudge=False):
        self.calls.append(("save", config, case, preview["status"], body) + (("nudge",) if nudge else ()))
        return {"status": "created"}

    def draft(self, line, **kwargs):
        return draft_from_line(SecretarySheet(self.ws, SHEET), self.base, self.recipients, line, NOW,
                               build=self.build, save=self.save, thread_labels=self.thread_labels, **kwargs)

    def test_a_line_reads_only_its_thread_and_saves_one_draft_to_the_approved_correspondent(self):
        self.result = report()
        result = self.draft("For the agent: case cedar · Pat · 2026-11-22 · thread aaaa0001")
        (_, config), (_, saved, case, status, body) = self.calls
        self.assertIs(config, saved)
        self.assertEqual((config.thread_ids, config.enrolled, set(config.cases)), ({"aaaa0001"}, {"aaaa0001"}, {"cedar"}))
        self.assertEqual(config.cases["cedar"]["draft_recipient"], "client@example.test")
        self.assertEqual((case, status, body), ("cedar", "for_review", None))
        self.assertEqual(result["requests"], [R["a"], R["b"]])
        self.assertEqual((result["replies_due"], result["gmail_draft"]), (1, {"status": "created"}))
        self.assertEqual(self.ws.writes(), [])

    def test_a_request_line_works_and_the_owner_text_is_passed_through(self):
        self.result = report()
        self.draft(f"• cedar · Pat · 0 days · request {R['b']}", body="We will send Dana.")
        self.assertEqual(self.calls[-1][-1], "We will send Dana.")

    def test_exact_request_requires_one_row_even_when_duplicates_share_a_thread(self):
        request_id = R["b"]
        line = f"request {request_id}"
        self.result = report()
        self.result["ours"][0]["id"] = request_id
        self.assertEqual(self.draft(line, exact_request_id=request_id)["requests"], [request_id])
        self.calls.clear()
        self.label_reads.clear()
        self.ws.tabs["ToDo"][1][0] = request_id
        with self.assertRaisesRegex(SheetError, "exactly one ToDo row"):
            self.draft(line, exact_request_id=request_id)
        self.assertEqual((self.calls, self.label_reads), ([], []))

    def test_exact_request_refuses_a_different_verified_action_in_the_same_thread(self):
        self.result = report()
        self.result["ours"][0]["id"] = R["a"]
        with self.assertRaisesRegex(SheetError, "verified Gmail action does not match"):
            self.draft(f"request {R['b']}", exact_request_id=R["b"])
        self.assertEqual([call[0] for call in self.calls], ["build"])

    def test_settled_or_ambiguous_lines_read_no_mail(self):
        for line in (f"request {R['c']}", "thread cccc0001"):
            with self.assertRaisesRegex(SheetError, "settled"):
                self.draft(line)
        for row in self.ws.tabs["ToDo"][1:3]:
            row[6] = "t-cedar-01"  # a thread ID that is not a Gmail ID
        with self.assertRaisesRegex(SheetError, "exactly one Gmail thread"):
            self.draft("thread t-cedar-01")
        self.ws.tabs["ToDo"][2][6] = "aaaa0002"
        self.ws.tabs["ToDo"][2][0] = R["a"]  # the same request ID, now in two threads
        with self.assertRaisesRegex(SheetError, "exactly one Gmail thread"):
            self.draft(f"request {R['a']}")
        self.assertEqual(self.calls, [])

    def test_a_case_without_an_approved_recipient_reads_no_mail(self):
        with self.assertRaisesRegex(BriefConfigError, "willow"):
            self.draft("thread dddd0001")
        self.assertEqual(self.calls, [])

    def test_only_a_thread_with_the_approved_label_and_no_other_case_label_is_used(self):
        cases = [({"INBOX"}, "does not carry the Case/Cedar label"),
                 ({"Case/Pine", "INBOX"}, "does not carry the Case/Cedar label"),
                 ({"Case/Cedar", "Case/Pine"}, r"another case's label \(Case/Pine\)")]
        for labels, message in cases:
            self.gmail_labels = {"aaaa0001": labels}
            with self.assertRaisesRegex(SheetError, message):
                self.draft("thread aaaa0001")
        self.assertEqual(self.calls, [])
        # The Index label is not trusted: editing it changes nothing, and a review label is allowed.
        self.ws.tabs["Index"][1][1] = "Case/Pine"
        self.gmail_labels = {"aaaa0001": {"Case/Cedar", "Case/Review"}}
        self.result = report()
        self.assertEqual(self.draft("thread aaaa0001")["gmail_draft"], {"status": "created"})
        self.assertEqual(self.label_reads[-1], "aaaa0001")

    def test_draft_settings_need_an_address_and_a_case_label_per_case(self):
        for entry in ("client@example.test", {"to": "client@example.test"}, {"to": "c@x.test", "label": "Case/Review"},
                      {"to": "c@x.test", "label": "Inbox"}, {"to": "", "label": "Case/Cedar"}):
            self.path.write_text(json.dumps({"draft_recipients": {"cedar": entry}}))
            with self.assertRaisesRegex(BriefConfigError, "draft_recipients.cedar"):
                draft_recipients(self.path)

    def test_the_draft_goes_to_the_requests_own_correspondent_when_the_case_approves_them(self):
        self.path.write_text(json.dumps({**json.loads(self.path.read_text()), "draft_recipients": {
            "cedar": {"to": ["client@example.test", "@cedar-partner.test"], "label": "Case/Cedar"}}}))
        self.recipients = draft_recipients(self.path)
        rows = self.ws.tabs["ToDo"]
        at = rows[0].index("counterpart_address")
        for address, approved in (("Dana@Cedar-Partner.test", "dana@cedar-partner.test"),
                                  ("client@example.test", "client@example.test")):
            self.calls.clear()
            rows[1][at] = rows[2][at] = address
            self.result = report()
            self.draft("thread aaaa0001")
            self.assertEqual(self.calls[0][1].cases["cedar"]["draft_recipient"], approved)
        self.calls.clear()
        for addresses, message in ((("someone@else.test", "someone@else.test"), "not on the case's approved"),
                                   (("client@example.test", "dana@cedar-partner.test"), "exactly one correspondent"),
                                   (("evil@cedar-partner.test.evil", "evil@cedar-partner.test.evil"), "not on the case's approved"),
                                   (("x@evil.test,dana@cedar-partner.test",) * 2, "malformed"),
                                   (("x@evil.test dana@cedar-partner.test",) * 2, "malformed")):
            rows[1][at], rows[2][at] = addresses
            with self.assertRaisesRegex((BriefConfigError, SheetError), message):
                self.draft("thread aaaa0001")
        self.assertEqual((self.calls, self.label_reads[-1:]), ([], ["aaaa0001"]))

    def test_draft_lists_refuse_public_mail_domains(self):
        for to in (["@gmail.com"], [], ["client"], ["@yahoo.co.jp", "client@example.test"]):
            self.path.write_text(json.dumps({"draft_recipients": {"cedar": {"to": to, "label": "Case/Cedar"}}}))
            with self.assertRaisesRegex(BriefConfigError, "draft_recipients.cedar"):
                draft_recipients(self.path)
        self.path.write_text(json.dumps({"draft_recipients": {"cedar": {"to": ["A@Example.test"], "label": "Case/Cedar"}}}))
        self.assertEqual(draft_recipients(self.path)["cedar"]["to"], ["a@example.test"])

    def test_a_wait_line_saves_a_reminder_and_a_mixed_line_is_refused(self):
        rows = self.ws.tabs["ToDo"]
        kind = rows[0].index("kind")
        rows[1][kind] = rows[2][kind] = "awaiting_reply"
        self.result = report()
        result = self.draft("thread aaaa0001", body="Just checking in.")
        self.assertEqual((result["draft"], self.calls[-1][-1]), ("reminder", "nudge"))
        rows[2][kind] = "reply_needed"
        self.calls.clear()
        with self.assertRaisesRegex(SheetError, "mix replies owed and waits"):
            self.draft("thread aaaa0001")
        self.assertEqual(self.calls, [])

    def test_incomplete_evidence_or_a_refused_save_is_held_not_reported_as_saved(self):
        self.result = report(coverage="partial")
        self.assertEqual(self.draft("thread aaaa0001")["preview"]["status"], "needs_review")

        def refuse(*args):
            raise MailUnavailable("Select a case with exactly one confirmed reply due before saving a draft.")
        self.save = refuse
        self.result = report(ours=2)
        result = self.draft("thread aaaa0001")
        self.assertEqual(result["gmail_draft"]["status"], "held")
        self.assertIn("exactly one", result["gmail_draft"]["issue"])


if __name__ == "__main__":
    unittest.main()
