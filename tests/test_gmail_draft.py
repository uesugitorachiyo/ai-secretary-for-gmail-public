import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from okf_memory.gmail_draft import save_draft
from okf_memory.mail_reader import BriefConfig, MailUnavailable


class GmailDraftTests(unittest.TestCase):
    thread = "abc"
    parent = "abc"
    body = "I received the revised quantity."
    cutoff = "2026-11-21T12:00:00Z"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        config = root / "gmail.json"
        config.write_text(json.dumps({
            "adapter": "gmail-enrolled", "account": "desk@example.test", "allow_gmail_to_agent": True,
            "thread_expansion": "enrolled", "thread_ids": [self.thread], "enrolled_threads": [self.thread],
            "cases": {"proof": {"name": "Fictional proof", "threads": [self.thread],
                                "draft_recipient": "printer@example.test"}},
        }))
        self.config = BriefConfig.load(config)
        self.report = {"verified_through": self.cutoff, "ours": [{"case": "proof", "id": "action",
                       "sources": [{"id": self.parent, "date": "2026-11-21T11:59:59Z",
                                    "verification": "verified"}]}]}
        self.preview = {"status": "for_review", "drafts": [{"action_id": "action", "body": self.body}]}
        self.messages = [self.message(self.parent, ["INBOX"], {
            "From": "Printer <printer@example.test>", "To": "Desk <desk@example.test>",
            "Subject": "Fictional proof", "Message-ID": "<parent@example.test>",
        }, "Please confirm receipt.")]
        self.calls = []
        self.lost_result = False
        home = patch("okf_memory.gmail_draft.Path.home", return_value=root)
        home.start()
        self.addCleanup(home.stop)
        connector = patch("okf_memory.gmail_draft._with_connector", side_effect=self.connector)
        connector.start()
        self.addCleanup(connector.stop)

    def message(self, ref, labels, headers, body):
        return {"id": ref, "thread_id": self.thread, "label_ids": labels, "internal_date": "1795262399000",
                "payload": {"mime_type": "text/plain", "body": {"content": body},
                            "headers": [{"name": k, "value": v} for k, v in headers.items()]}}

    async def connector(self, account, operation, *, allow_draft):
        self.assertEqual(account, "desk@example.test")
        self.assertTrue(allow_draft)

        async def call(tool, args):
            self.calls.append(tool)
            if tool == "gmail.list_labels":
                return {"labels": []}
            if tool == "gmail.get_profile":
                return {"email": account}
            if tool == "gmail.read_email_thread":
                self.assertEqual(args["thread_id"], self.thread)
                return {"id": self.thread, "messages": list(self.messages)}
            self.assertEqual(tool, "gmail.create_draft")
            self.assertEqual(args["reply_message_id"], self.parent)
            self.assertEqual(args["to"], "printer@example.test")
            self.assertEqual(args["payload"]["body"]["content"], self.body)
            if self.lost_result:
                raise MailUnavailable("Gmail could not verify the requested source.")
            draft = self.message("def", ["DRAFT"], {"From": account, "To": args["to"],
                                 "In-Reply-To": "<parent@example.test>"},
                                 self.body + "\n\nOn Sat, Printer wrote:\n> Please confirm receipt.")
            self.messages.append(draft)
            return {"id": "draft-id", "message": draft}

        return await operation(call, None)

    def test_create_readback_reuses_quote_and_preserves_owner_edits(self):
        def run():
            return save_draft(self.config, "proof", self.report, self.preview)["status"]

        self.assertEqual(run(), "saved")
        self.assertEqual(run(), "reused")
        self.messages[-1]["payload"]["body"]["content"] = "Owner added a different reply."
        self.assertEqual(run(), "existing_draft")
        self.assertEqual(self.calls.count("gmail.create_draft"), 1)

    def test_unknown_write_is_not_retried(self):
        self.lost_result = True
        with self.assertRaises(MailUnavailable):
            save_draft(self.config, "proof", self.report, self.preview)
        with self.assertRaisesRegex(MailUnavailable, "previous draft save has an unknown outcome"):
            save_draft(self.config, "proof", self.report, self.preview)
        self.assertEqual(self.calls.count("gmail.create_draft"), 1)

    def test_ambiguous_destination_and_stale_source_hold_the_write(self):
        self.messages[0]["payload"]["headers"].append({"name": "Reply-To", "value": "other@example.test"})
        with self.assertRaisesRegex(MailUnavailable, "one-to-one reply scope"):
            save_draft(self.config, "proof", self.report, self.preview)
        self.messages.append(self.message("fed", ["SENT"], {}, "Already answered."))
        self.messages[-1]["internal_date"] = "1795262401000"
        with self.assertRaisesRegex(MailUnavailable, "no longer the latest"):
            save_draft(self.config, "proof", self.report, self.preview)
        self.assertNotIn("gmail.create_draft", self.calls)


class ReminderDraftTests(GmailDraftTests):
    """A reminder follows up the latest one-to-one email of a wait (reference video 18:20)."""

    body = "Just checking in on the proof. Could you send it this week?"

    def setUp(self):
        super().setUp()
        self.report["theirs"], self.report["ours"] = self.report["ours"], []
        # The owner's own request is the latest email, sent to the printer alone.
        self.messages[0] = self.message(self.parent, ["SENT"], {
            "From": "Desk <desk@example.test>", "To": "Printer <printer@example.test>",
            "Subject": "Fictional proof", "Message-ID": "<parent@example.test>"}, "Could you send the proof?")

    def remind(self, body=None):
        return save_draft(self.config, "proof", self.report, self.preview, self.body if body is None else body,
                          nudge=True)["status"]

    def test_create_readback_reuses_quote_and_preserves_owner_edits(self):
        self.assertEqual(self.remind(), "saved")
        self.assertEqual(self.remind(), "reused")
        self.assertEqual(self.calls.count("gmail.create_draft"), 1)

    def test_a_promise_from_the_correspondent_can_be_followed_up_too(self):
        self.messages[0] = self.message(self.parent, ["INBOX"], {
            "From": "Printer <printer@example.test>", "To": "desk@example.test",
            "Subject": "Fictional proof", "Message-ID": "<parent@example.test>"}, "I will send it by Friday.")
        self.assertEqual(self.remind(), "saved")

    def test_unknown_write_is_not_retried(self):
        self.lost_result = True
        with self.assertRaises(MailUnavailable):
            self.remind()
        with self.assertRaisesRegex(MailUnavailable, "previous draft save has an unknown outcome"):
            self.remind()

    def test_ambiguous_destination_and_stale_source_hold_the_write(self):
        from okf_memory.mail_reader import BriefConfigError
        for name, value in (("Cc", "boss@example.test"), ("Bcc", "x@example.test")):
            with self.subTest(header=name):
                self.messages[0]["payload"]["headers"].append({"name": name, "value": value})
                with self.assertRaisesRegex(MailUnavailable, "one-to-one reply scope"):
                    self.remind()
                self.messages[0]["payload"]["headers"].pop()
        self.messages[0]["payload"]["headers"][1]["value"] = "Printer <printer@example.test>, other@example.test"
        with self.assertRaisesRegex(MailUnavailable, "one-to-one reply scope"):
            self.remind()
        with self.assertRaisesRegex(BriefConfigError, "needs its text"):
            save_draft(self.config, "proof", self.report, self.preview, None, nudge=True)
        # Without nudge, the owner's own latest email is never a reply source.
        self.report["ours"] = self.report["theirs"]
        with self.assertRaisesRegex(MailUnavailable, "no longer the latest"):
            save_draft(self.config, "proof", self.report, self.preview)
        self.assertNotIn("gmail.create_draft", self.calls)
