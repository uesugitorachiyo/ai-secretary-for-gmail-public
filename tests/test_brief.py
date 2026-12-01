"""Exercise the actual S1 commands and read-only scope boundary without network calls."""

import base64
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit
from unittest.mock import patch

from tests.localization_fixtures import JA_FIXTURE
from okf_memory import brief
from okf_memory.gmail_connector import ConnectorReader
from okf_memory.mail_reader import (
    Attachment, BriefConfig, BriefConfigError, EnrolledGmailReader, GmailReader,
    Mail, MailUnavailable, Snapshot, SnapshotReader, timestamp,
)
from okf_memory.models import SourceRef

DEMO = Path(__file__).resolve().parents[1] / "fixtures/gmail_brief/demo.json"
CUT = "2026-11-06T16:00:00Z"


def answer(config, messages, pdf):
    refs = {m["id"] for m in messages}
    actions = [
        {"case": "pine", "opening_id": "Pine1", "slot": 1, "action": "Send the blue proof",
         "state": "our_reply", "sources": ["Pine1"]},
        {"case": "maple", "opening_id": "Maple1", "slot": 1, "action": "Send the dimensions",
         "state": "our_reply", "sources": ["Maple1"]},
        {"case": "cove", "opening_id": "Cove1", "slot": 1, "action": "Send the legend",
         "state": "our_reply", "sources": ["Cove1"]},
    ]
    if "Pine2" in refs:
        actions[0].update(state="waiting_on_other", sources=["Pine1", "Pine2"], action="Supply the sample number")
    if "Maple2" in refs:
        actions[1].update(state="closed", sources=["Maple2"])
    return {"actions": actions, "corrections": [], "attachment_facts": []}


class BriefTests(unittest.TestCase):
    def test_repeated_schedule_receipt_keeps_the_original_action_identity(self):
        config = BriefConfig.load(DEMO)
        start = timestamp("2026-11-02T08:00:00Z")
        middle = timestamp("2026-11-02T08:01:00Z")
        end = timestamp("2026-11-02T08:02:00Z")
        sender = "sender@example.test"
        original = Mail(SourceRef("old", "gmail", start.isoformat()), "AC-1", start, "incoming",
                        "The review is on Tuesday. Please confirm that you received this schedule.",
                        "https://example.test/old", sender=sender)
        update = Mail(SourceRef("new", "gmail", end.isoformat()), "AC-1", end, "incoming",
                      "Correction: the review moved to Friday. Please reply only to acknowledge receipt of the updated schedule.",
                      "https://example.test/new", sender=sender)
        reply = Mail(SourceRef("sent", "gmail", CUT), "AC-1", timestamp(CUT), "outgoing",
                     "Received the revised schedule for Friday.", "https://example.test/sent")
        earlier_reply = Mail(SourceRef("earlier", "gmail", middle.isoformat()), "AC-1", middle,
                             "outgoing", "Received the Tuesday schedule.", "https://example.test/earlier")
        correction = {"case": "atlas", "previous_id": "old", "correction_id": "new",
                      "previous_value": "Tuesday", "current_value": "Friday"}

        def action(opening, state, sources, text="Acknowledge receipt of the review schedule"):
            return {"case": "atlas", "opening_id": opening, "slot": 1, "state": state,
                    "action": text, "sources": sources}

        def report(messages, actions, corrections):
            def reader(_config):
                return type("Reader", (), {"read": lambda _, end, case: Snapshot(end, start, end, list(messages))})()

            return brief.build_brief(config, timestamp(CUT), reader_factory=reader,
                                     classifier=lambda *_: {"actions": actions, "corrections": corrections,
                                                            "attachment_facts": []})

        baseline = report([original], [action("old", "our_reply", ["old"])], [])
        expected_id = baseline["ours"][0]["id"]
        split = [action("old", "closed", ["old", "new"]), action("new", "our_reply", ["new"])]
        open_report = report([original, update], split, [correction])
        self.assertEqual(open_report["closed"], [])
        self.assertEqual(open_report["ours"][0]["id"], expected_id)
        self.assertEqual([ref["id"] for ref in open_report["ours"][0]["sources"]], ["old", "new"])
        closed = report([original, update, reply], [action("new", "closed", ["new", "sent"])], [correction])
        self.assertEqual(closed["ours"], [])
        self.assertEqual(closed["closed"][0]["id"], expected_id)
        self.assertEqual([ref["id"] for ref in closed["closed"][0]["sources"]], ["old", "new", "sent"])

        already_answered = report([original, earlier_reply, update], split, [correction])
        self.assertNotEqual(already_answered["ours"][0]["id"], expected_id)
        distinct_decision = report([original, update],
                                   [action("old", "closed", ["old", "new"], "Approve the estimate"), split[1]],
                                   [correction])
        self.assertNotEqual(distinct_decision["ours"][0]["id"], expected_id)

    def test_native_attachment_rejects_exclusion_before_or_during_download(self):
        reader = EnrolledGmailReader(BriefConfig.load(DEMO))
        attachment = Attachment("Q17.pdf", "application/pdf", 3, "pdf-id")
        thread = next(iter(reader.config.enrolled))
        message = Mail(SourceRef("abcd", "gmail", CUT), thread, timestamp(CUT),
                       "incoming", "A fictional quote.", "https://mail.google.com/",
                       (attachment,), frozenset({"INBOX"}))
        with (patch.object(reader, "_exclusions", return_value={"TRASH"}),
              patch.object(reader, "_get") as request):
            original = {"id": "abcd", "threadId": thread, "labelIds": ["INBOX"]}
            excluded = {**original, "labelIds": ["INBOX", "TRASH"]}
            request.return_value = excluded
            with self.assertRaises(MailUnavailable):
                reader.attachment(message, attachment)
            self.assertEqual(request.call_count, 1)
            request.side_effect = [original, {"data": "YWJj"}, excluded]
            with self.assertRaises(MailUnavailable):
                reader.attachment(message, attachment)
            request.side_effect = [original, {"data": "YWJj"}, original]
            self.assertEqual(reader.attachment(message, attachment), (b"abc", message.url))

    def test_case_labels_route_same_sender_and_hold_ambiguous_bodies(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "config.json"
            config.write_text(json.dumps({
                "account": "desk@example.test", "fixture": "mailbox.json", "label_id": "pilot",
                "cases": {"pine": {"name": "Pine", "routing_labels": ["L1"]},
                          "maple": {"name": "Maple", "routing_labels": ["L2"]}},
            }))
            messages = []
            for ref, labels in (("P1", ["L1"]), ("M1", ["L2"]),
                                ("A1", ["L1", "L2"]), ("E1", ["L1", "TRASH"])):
                messages.append({"id": ref, "thread": ref, "date": CUT, "labels": ["pilot", *labels],
                                 "from": "sender@example.test", "to": ["desk@example.test"],
                                 "path": f"{ref}.txt"})
            for ref in ("P1", "M1"):
                (root / f"{ref}.txt").write_text("A fictional request.")
            (root / "mailbox.json").write_text(json.dumps({"account": "desk@example.test", "messages": messages, "verified_through": CUT}))

            def classify(_config, records, _pdf):
                self.assertEqual({row["id"]: row["case"] for row in records}, {"P1": "pine", "M1": "maple"})
                return {"actions": [], "corrections": [], "attachment_facts": []}

            result = brief.build_brief(BriefConfig.load(config), timestamp(CUT), classifier=classify)
            self.assertEqual(result["scope"]["messages_read"], 2)
            self.assertEqual(result["issues"], [])
            self.assertEqual([row["sources"][0]["id"] for row in result["review"]], ["A1"])

            messages[1]["thread"] = messages[0]["thread"]
            (root / "mailbox.json").write_text(json.dumps(
                {"account": "desk@example.test", "messages": messages, "verified_through": CUT}))
            with patch("okf_memory.brief.classify", side_effect=AssertionError("Conflicting thread must stay out")):
                result = brief.build_brief(BriefConfig.load(config), timestamp(CUT), case="pine")
            self.assertEqual(result["scope"]["messages_read"], 1)
            self.assertEqual({row["sources"][0]["id"] for row in result["review"]}, {"A1", "M1", "P1"})

    def test_gmail_label_conflict_is_reviewed_without_full_body_fetch(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.json"
            config.write_text(json.dumps({
                "adapter": "gmail", "account": "desk@example.test", "allow_gmail_to_agent": True,
                "label_id": "pilot", "cases": {
                    "pine": {"name": "Pine", "routing_labels": ["L1"]},
                    "cove": {"name": "Cove", "routing_labels": ["L2"]},
                }
            }))
            def request(_reader, route, **params):
                if route == ["getProfile"]:
                    return {"emailAddress": "desk@example.test"}
                if route == ["labels", "list"]:
                    return {"labels": [{"id": "Label_42", "name": "AI Memory / Exclude"}]}
                if route == ["messages", "list"]:
                    return {"messages": [{"id": "abcd"}, {"id": "beef"}]}
                self.assertEqual(params["format"], "metadata")
                ref = params["id"]
                return {"id": ref, "threadId": ref,
                        "labelIds": ["pilot", "L1", "L2" if ref == "abcd" else "Label_42"],
                        "internalDate": str(int(timestamp(CUT).timestamp() * 1000))}
            with patch.object(GmailReader, "_get", request):
                result = brief.build_brief(BriefConfig.load(config), timestamp(CUT))
            self.assertEqual(result["scope"]["messages_read"], 0)
            self.assertEqual([row["sources"][0]["id"] for row in result["review"]], ["abcd"])

    def test_reply_preview_uses_current_term_and_holds_unverified_replies(self):
        original = {"id": "M01", "date": "2026-11-04T08:09:00Z", "url": "M01.txt"}
        correction = {"id": "M04", "date": "2026-11-04T08:10:00Z", "url": "M04.txt"}
        action = {"id": "action", "action": "Confirm the revised deadline",
                  "sources": [correction], "dependency": "Check approval with accounting"}
        report = {"coverage": "complete", "verified_through": CUT, "review": [], "ours": [action],
                  "corrections": [{"previous_value": "Nov 6", "current_value": "Nov 9",
                                   "sources": [original, correction]}]}
        preview = brief._reply_preview(report)
        self.assertEqual(preview["status"], "for_review")
        draft, = preview["drafts"]
        self.assertIn("Nov 9", draft["body"])
        self.assertNotIn("Nov 6", draft["body"])
        self.assertIn("[Check this dependency", draft["body"])
        self.assertEqual({source["url"] for source in draft["sources"]}, {"M01.txt", "M04.txt"})
        for changes in ({"coverage": "partial"}, {"review": [{"id": "unknown"}]},
                        {"verified_through": None}):
            with self.subTest(changes=changes):
                self.assertEqual(brief._reply_preview({**report, **changes}),
                                 {"status": "needs_review", "drafts": []})
        self.assertEqual(brief._reply_preview({**report, "ours": []}),
                         {"status": "no_reply_due", "drafts": []})

    def test_connector_case_pdf_bytes_and_separately_stored_pdf(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({
                "adapter": "gmail-connector", "account": "desk@example.test",
                "thread_ids": ["abc"], "thread_expansion": "enrolled",
                "allow_gmail_to_agent": True, "cases": {"pine": {"name": "Pine", "threads": ["abc"]}},
            }))
            config = BriefConfig.load(path)
        data = DEMO.with_name("Q17.pdf").read_bytes()
        body = {"size": len(data), "base64_url_content": base64.urlsafe_b64encode(data).decode()}
        pdf = {"mime_type": "application/pdf", "filename": "Q17.pdf", "body": body}
        item = {"id": "def", "thread_id": "abc", "label_ids": ["INBOX"],
                "internal_date": int(timestamp(CUT).timestamp() * 1000),
                "payload": {"headers": [{"name": "From", "value": "customer@example.test"},
                                        {"name": "To", "value": "desk@example.test"}],
                            "mime_type": "multipart/mixed", "parts": [
                                {"mime_type": "text/plain", "body": {"content": "Please confirm."}}, pdf]}}
        def classify(config, records, attachment):
            return {"actions": [{"case": "pine", "opening_id": "def", "slot": 1,
                                 "action": "Confirm receipt", "state": "our_reply", "sources": ["def"]}],
                    "corrections": [], "attachment_facts": [
                        {"page": 1, "quote": "USD 3650"}] if attachment else []}

        with patch("okf_memory.gmail_connector._fetch", return_value=([{"id": "abc", "messages": [item]}], set())):
            with patch("okf_memory.brief._pdf_pages", return_value=["USD 3650"]) as extract:
                report = brief.build_brief(config, timestamp(CUT), "pine", True, "Q17.pdf", classifier=classify)
            extract.assert_called_once_with(data)
            self.assertEqual(report["coverage"], "complete")
            self.assertEqual(report["attachment_facts"][0]["source"]["id"], "def")
            for change, reason in [({"size": 1}, "do not match"),
                                   ({"base64_url_content": None, "attachment_id": "external"}, "separately")]:
                pdf["body"] = {**body, **change}
                report = brief.build_brief(config, timestamp(CUT), "pine", True, "Q17.pdf", classifier=classify)
                self.assertEqual(report["coverage"], "partial")
                self.assertEqual(report["attachment_facts"], [])
                self.assertEqual(len(report["ours"]), 1)
                self.assertIn(reason, report["issues"][0])
                self.assertIn(report["ours"][0]["sources"][0]["url"], report["issues"][0])

    def test_detached_connector_pdf_rechecks_parent_and_uses_original_resource(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import asyncio
        from okf_memory.gmail_connector import _download_pdf
        from okf_memory.mail_reader import Attachment
        data = DEMO.with_name("Q17.pdf").read_bytes()
        config = SimpleNamespace(account="desk@example.test", thread_ids={"abc"}, exclude_labels={"TRASH"})
        message = SimpleNamespace(thread="abc", source=SimpleNamespace(ref_id="def"))
        attachment = Attachment("Q17.pdf", "application/pdf", len(data), "0")
        part = {"filename": "Q17.pdf", "mime_type": "application/pdf", "read_attachment_supported": True,
                "body": {"size": len(data), "attachment_id": "complete-provider-id"}}
        parent = {"id": "def", "thread_id": "abc", "label_ids": ["INBOX"], "payload": part}
        file_result = {"file_uri": "resource://fictional/pdf", "content": "preview"}
        calls = []
        async def call(tool, args):
            calls.append((tool, args))
            return {"gmail.list_labels": {"labels": []}, "gmail.read_email": parent,
                    "gmail.read_attachment": file_result}[tool]
        resource = AsyncMock(return_value=data)
        async def connect(account, operation):
            self.assertEqual(account, config.account)
            return await operation(call, resource)
        with patch("okf_memory.gmail_connector._with_connector", side_effect=connect):
            self.assertEqual(asyncio.run(_download_pdf(config, message, attachment)), data)
            self.assertEqual(calls[-1], ("gmail.read_attachment",
                             {"message_id": "def", "attachment_id": "complete-provider-id"}))
            resource.assert_awaited_once_with("resource://fictional/pdf")
            url = "https://example.oaiusercontent.com/files/fictional/raw?sig=example"
            hosted = {"file_uri": {"download_url": url, "file_name": "Q17.pdf", "mime_type": "application/pdf"},
                      "filename": "Q17.pdf", "mime_type": "application/pdf", "size_bytes": len(data),
                      "message_id": "def", "attachment_id": "complete-provider-id"}
            with (patch.dict(file_result, hosted), patch("okf_memory.gmail_connector._hosted_pdf",
                                                         return_value=data) as fetch):
                self.assertEqual(asyncio.run(_download_pdf(config, message, attachment)), data)
                fetch.assert_called_once_with(url, len(data))
                file_result["message_id"] = "another-message"
                with self.assertRaises(brief.MailUnavailable):
                    asyncio.run(_download_pdf(config, message, attachment))
                self.assertEqual(fetch.call_count, 1)
            del part["body"]["attachment_id"]
            asyncio.run(_download_pdf(config, message, attachment))
            self.assertEqual(calls[-1][1], {"message_id": "def", "filename": "Q17.pdf"})
            for field, value in [("thread_id", "bad"), ("id", "bad"), ("label_ids", ["TRASH"])]:
                calls.clear()
                with patch.dict(parent, {field: value}), self.assertRaises(brief.MailUnavailable):
                    asyncio.run(_download_pdf(config, message, attachment))
                self.assertNotIn("gmail.read_attachment", [tool for tool, args in calls])
            with patch.dict(part, {"read_attachment_supported": False}), self.assertRaises(brief.MailUnavailable):
                asyncio.run(_download_pdf(config, message, attachment))

    def test_hosted_pdf_requires_a_bounded_original_download(self):
        from okf_memory.gmail_connector import _hosted_pdf
        url = "https://example.oaiusercontent.com/files/fictional/raw?sig=example"
        with patch("okf_memory.gmail_connector.HTTPSConnection") as connect:
            for other in (url.replace("https:", "http:"), url.replace(".com/", ".com.example/"),
                          url.replace("/raw?", "/preview?"), url.replace("example.", "user@example.")):
                with self.assertRaises(brief.MailUnavailable):
                    _hosted_pdf(other, 4)
            connect.assert_not_called()
            response = connect.return_value.getresponse.return_value
            response.status = 302
            with self.assertRaises(brief.MailUnavailable):
                _hosted_pdf(url, 4)
            response.read.assert_not_called()
            response.status = 200
            response.read.return_value = b"12345"
            with self.assertRaises(brief.MailUnavailable):
                _hosted_pdf(url, 4)
            response.read.assert_called_once_with(5)

    def test_live_connector_checks_membership_limits_and_exclusions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({
                "adapter": "gmail-connector", "account": "desk@example.test",
                "thread_ids": ["abc"], "thread_expansion": "enrolled",
                "allow_gmail_to_agent": True, "cases": {"pine": {"name": "Pine", "threads": ["abc"]}},
            }))
            reader = ConnectorReader(BriefConfig.load(path))
            item = {"thread_id": "abc", "id": "abc", "label_ids": ["INBOX"],
                    "internal_date": int(timestamp(CUT).timestamp() * 1000), "payload": {
                        "headers": [{"name": "From", "value": "customer@example.test"},
                                    {"name": "To", "value": "desk@example.test"}],
                        "mime_type": "multipart/alternative", "parts": [
                            {"mime_type": "text/plain", "body": {"content": "Please send the proof."}}]}}
            excluded = dict(item, id="def", label_ids=["Label_private"], payload=None)
            rows = [{"id": "abc", "messages": [item, excluded]}]
            with patch("okf_memory.gmail_connector._fetch", return_value=(rows, {"Label_private"})) as fetch:
                snap = reader.read(timestamp(CUT))
                fetch.assert_awaited_once_with("desk@example.test", {"abc"})
                self.assertEqual([m.source.ref_id for m in snap.messages], ["abc"])
                self.assertEqual(snap.verified_through, timestamp(CUT))
                self.assertTrue(snap.messages[0].url.endswith("#all/abc"))
            retained = {"abc": snap.messages[0]}
            with patch("okf_memory.gmail_connector._fetch", return_value=(rows, {"Label_private"})):
                # Source identity and direction are checked, but a retained body is never decoded.
                item["payload"]["parts"] = []
                replay = reader.read(timestamp(CUT), retained=retained)
                self.assertEqual((replay.connector_messages_received, replay.messages), (2, []))
                item["label_ids"].append("Label_private")
                with self.assertRaisesRegex(brief.MailUnavailable, "retained Gmail source"):
                    reader.read(timestamp(CUT), retained=retained)
            for rows in ([], [{"id": "def", "messages": [item]}],
                         [{"id": "abc", "messages": [item] * 100}],
                         [{"id": "abc", "messages": [dict(item, thread_id="def")]}]):
                with patch("okf_memory.gmail_connector._fetch", return_value=(rows, set())):
                    with self.assertRaises(brief.MailUnavailable):
                        reader.read(timestamp(CUT))

    def test_cli_reads_originals_and_shifts_owners_on_new_day(self):
        from okf_memory.cli import main
        outputs = []
        for as_of in (CUT, "2026-11-07T16:00:00Z"):
            output = io.StringIO()
            with (patch("okf_memory.brief.classify", side_effect=answer),
                  patch("sys.argv", ["okf", "morning-brief", "--config", str(DEMO), "--as-of", as_of, "--format", "json"]),
                  contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_status):
                main()
            self.assertEqual(exit_status.exception.code, 0)
            outputs.append(json.loads(output.getvalue()))
        first, second = outputs
        self.assertEqual({a["case"] for a in first["ours"]}, {"pine", "maple", "cove"})
        self.assertEqual([a["case"] for a in second["ours"]], ["cove"])
        self.assertEqual([a["case"] for a in second["theirs"]], ["pine"])
        self.assertEqual([a["case"] for a in second["closed"]], ["maple"])
        pine = next(a for a in first["ours"] if a["case"] == "pine")
        self.assertEqual(pine["id"], second["theirs"][0]["id"])
        for action in second["ours"] + second["theirs"]:
            for source in action["sources"]:
                path = Path(unquote(urlsplit(source["url"]).path))
                self.assertTrue(path.read_text().startswith(source["id"]))

    def test_past_snapshot_does_not_claim_current_reply_owner(self):
        config = BriefConfig.load(DEMO)
        result = brief.build_brief(config, timestamp("2026-11-09T00:00:00Z"), classifier=answer)
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(result["ours"], [])
        self.assertEqual(result["theirs"], [])
        self.assertNotEqual(result["requested_as_of"], result["verified_through"])
        pine = next(x for x in result["review"] if x["case"] == "pine")
        self.assertEqual(pine["state"], "unknown")
        self.assertEqual(pine["last_verified_state"], "waiting_on_other")
        self.assertEqual(result["closed"], [])
        maple = next(x for x in result["review"] if x["case"] == "maple")
        self.assertEqual((maple["state"], maple["last_verified_state"]), ("unknown", "closed"))
        self.assertEqual(maple["sources"][0]["id"], "Maple2")

    def test_case_does_not_supply_unrelated_originals_to_agent(self):
        seen = []
        def fake_classifier(config, records, pdf):
            seen.extend(x["id"] for x in records)
            return {"actions": [{"case": "atlas", "opening_id": "M01", "slot": 1,
                                 "state": "waiting_on_other", "action": "Send warranty term",
                                 "sources": ["M04", "M06"]}],
                    "corrections": [{"case": "atlas", "previous_value": "Friday", "current_value": "Monday",
                                     "previous_id": "M01", "correction_id": "M04"}],
                    "attachment_facts": [
                        {"page": 1, "quote": "Total including setup: USD 3650", "fact": "Total is USD 9999"},
                        {"page": 2, "quote": "Total including setup: USD 3650"},
                    ]}
        config = BriefConfig.load(DEMO)
        with patch("okf_memory.brief._pdf_pages", return_value=["Total including setup: USD 3650"]):
            result = brief.build_brief(config, timestamp(CUT), "atlas", True, classifier=fake_classifier)
        self.assertEqual(set(seen), {"M01", "M03", "M04", "M06", "M07"})
        self.assertEqual(result["corrections"][0]["sources"][-1]["id"], "M04")
        self.assertEqual(result["attachment_facts"][0]["source"]["id"], "M04")
        self.assertEqual(result["attachment_facts"][0]["page"], 1)
        self.assertEqual(result["attachment_facts"][0]["fact"], "Total including setup: USD 3650")
        self.assertEqual(len(result["attachment_facts"]), 1)
        findings = brief._text(result).split("Attachment findings")[-1]
        self.assertIn("M04.txt", findings)
        self.assertIn("Q17.pdf", findings.split("Attachment: ")[-1])
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual([row["state"] for row in result["theirs"]], ["waiting_on_other"])

    def test_out_of_scope_reference_demotes_confirmed_results(self):
        def broken(config, records, pdf):
            data = answer(config, records, pdf)
            data["actions"][0]["sources"] = ["outside-the-mailbox"]
            return data
        result = brief.build_brief(BriefConfig.load(DEMO), timestamp(CUT), classifier=broken)
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(result["ours"], [])
        self.assertTrue(result["issues"])

    def test_gmail_capture_requires_exact_scope_and_emits_original_thread_link(self):
        with tempfile.TemporaryDirectory() as location:
            root = Path(location)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "adapter": "gmail-snapshot", "account": "desk@example.test",
                "allow_gmail_to_agent": True, "snapshot": "capture.json",
                "thread_expansion": "enrolled", "thread_ids": ["abcd"],
                "cases": {"atlas": {"name": "Atlas", "threads": ["abcd"]}},
            }))
            capture = {
                "source": "gmail_connector", "account": "desk@example.test",
                "verified_through": CUT, "thread_ids": ["abcd"],
                "messages": [{"id": "ffff", "thread": "abcd", "date": CUT,
                              "labels": ["SENT"], "from": "desk@example.test",
                              "to": ["customer@example.test"], "path": "source.txt"}],
            }
            (root / "capture.json").write_text(json.dumps(capture))
            (root / "source.txt").write_text("Please confirm the warranty term.")
            config = BriefConfig.load(config_path)
            read = SnapshotReader(config).read(timestamp(CUT))
            self.assertEqual(read.issues, [])
            self.assertEqual(read.messages[0].direction, "outgoing")
            ref = read.messages[0].reference()
            self.assertEqual(ref["id"], "ffff")
            self.assertEqual(ref["url"], "https://mail.google.com/mail/u/?authuser=desk%40example.test#all/abcd")
            self.assertEqual(ref["verification"], "verified")
            capture["messages"][0]["thread"] = "beef"
            (root / "capture.json").write_text(json.dumps(capture))
            with self.assertRaises(BriefConfigError):
                SnapshotReader(config)

    def test_wrong_account_stops_before_message_reads(self):
        reader = GmailReader(BriefConfig.load(DEMO))
        with patch.object(reader, "_get", return_value={"emailAddress": "wrong@example.test"}) as request:
            with self.assertRaises(BriefConfigError):
                reader.read(timestamp(CUT))
        request.assert_called_once_with(["getProfile"])

    def test_existing_gmail_consent_does_not_enroll_another_runner(self):
        with tempfile.TemporaryDirectory() as location:
            cfg = Path(location) / "config.json"
            data = {**json.loads(DEMO.read_text()), "adapter": "gmail", "allow_gmail_to_agent": True}
            cfg.write_text(json.dumps(data))
            self.assertEqual(BriefConfig.load(cfg).runner, "claude")
            with self.assertRaises(BriefConfigError):
                BriefConfig.load(cfg, "codex")
            data["approved_gmail_runners"] = ["codex"]
            cfg.write_text(json.dumps(data))
            self.assertEqual(BriefConfig.load(cfg, "codex").model, "gpt-6.2-sol")
            with self.assertRaises(BriefConfigError):
                BriefConfig.load(cfg)

    def test_codex_requires_a_completed_text_only_turn(self):
        config = BriefConfig.load(DEMO, "codex")
        item = {"type": "agent_message", "text": '{"actions":[],"corrections":[],"attachment_facts":[]}'}
        completed = {"type": "item.completed", "item": item}
        end = {"type": "turn.completed"}
        for events, valid in [([completed, end], True), ([completed], False),
                              ([{"type": "item.started", "item": {"type": "command_execution"}},
                                completed, end], False)]:
            with self.subTest(events=events):
                output = "\n".join(json.dumps(event) for event in events)
                result = subprocess.CompletedProcess([], 0, stdout=output)
                with patch.object(brief.subprocess, "run", return_value=result) as call:
                    if valid:
                        self.assertEqual(brief.classify(config, [], None), json.loads(item["text"]))
                    else:
                        with self.assertRaises(brief.MailUnavailable):
                            brief.classify(config, [], None)
                    self.assertIn("--ephemeral", call.call_args.args[0])

    def test_antigravity_accepts_only_a_single_reply_turn_with_the_prompt_on_stdin(self):
        config = BriefConfig.load(DEMO, "antigravity")
        self.assertEqual(config.model, "gemini-4-neon-medium")
        text = '{"actions":[],"corrections":[],"attachment_facts":[]}'
        init = {"event": "init", "init": {"model": config.model}}
        step = lambda kind: {"event": "step_update", "step_update": {"step_type": kind, "state": "DONE"}}
        done = lambda status="SUCCESS", turns=1, response="```json\n" + text + "\n```": {
            "event": "result", "result": {"status": status, "num_turns": turns, "response": response}}
        cases = [([init, step("user_input"), step("agent_response"), done()], True),
                 ([init, step("user_input"), step("run_command"), step("agent_response"), done()], False),
                 ([init, step("user_input"), step("agent_response"), done("ERROR")], False),
                 ([init, step("user_input"), step("agent_response"), done(turns=2)], False),
                 ([init, step("user_input"), step("agent_response")], False),
                 ([init, done(), done()], False),
                 ([init, step("agent_response"), done(response="no json here")], False),
                 ([init, {"event": "permission_request"}, done()], False)]
        for events, valid in cases:
            with self.subTest(events=[e["event"] for e in events]):
                output = "\n".join(json.dumps(event) for event in events)
                result = subprocess.CompletedProcess([], 0, stdout=output)
                with patch.object(brief.subprocess, "run", return_value=result) as call:
                    if valid:
                        self.assertEqual(brief.classify(config, [{"id": "m1", "text": "Secret body"}], None),
                                         json.loads(text))
                    else:
                        with self.assertRaises(brief.MailUnavailable):
                            brief.classify(config, [], None)
                    argv, kwargs = call.call_args.args[0], call.call_args.kwargs
                    self.assertEqual(argv[0], "agy")
                    self.assertIn("--sandbox", argv)
                    self.assertFalse(any("Secret body" in part or "Evidence JSON" in part for part in argv))
                    message = json.loads(kwargs["input"])
                    self.assertEqual(message["event"], "user")
                    self.assertIn("Evidence JSON", message["message"]["content"])

    def test_antigravity_needs_its_own_gmail_approval_and_takes_a_model_override(self):
        with tempfile.TemporaryDirectory() as location:
            cfg = Path(location) / "gmail.json"
            data = {"adapter": "gmail", "account": "desk@example.test", "allow_gmail_to_agent": True,
                    "label_id": "Label_selected", "approved_gmail_runners": ["claude", "codex"],
                    "cases": {"atlas": {"name": "Atlas", "threads": ["thread"]}}}
            cfg.write_text(json.dumps(data))
            with self.assertRaises(BriefConfigError):
                BriefConfig.load(cfg, "antigravity")
            data.update(approved_gmail_runners=["antigravity"], antigravity_model="gemini-4-argon-high")
            cfg.write_text(json.dumps(data))
            self.assertEqual(BriefConfig.load(cfg, "antigravity").model, "gemini-4-argon-high")
            with self.assertRaises(BriefConfigError):
                BriefConfig.load(cfg, "gemini")

    def test_gmail_paginates_and_checks_exclusion_before_body_fetch(self):
        with tempfile.TemporaryDirectory() as location:
            config_path = Path(location) / "demo.json"
            config_path.write_text(json.dumps({
                "adapter": "gmail", "account": "desk@example.test", "allow_gmail_to_agent": True,
                "label_id": "Label_selected", "exclude_labels": ["Label_excluded"],
                "cases": {"atlas": {"name": "Atlas", "threads": ["thread"]}},
            }))
            reader = GmailReader(BriefConfig.load(config_path))
            date = int(timestamp("2026-11-05T18:00:00Z").timestamp() * 1000)
            def respond(route, **params):
                if route == ["getProfile"]:
                    return {"emailAddress": "desk@example.test"}
                if route == ["messages", "list"]:
                    if not params.get("pageToken"):
                        return {"messages": [{"id": "excluded"}], "nextPageToken": "page-2"}
                    self.assertEqual(params["pageToken"], "page-2")
                    return {"messages": [{"id": "correction"}]}
                meta = {"id": params["id"], "internalDate": str(date), "threadId": "thread",
                        "labelIds": ["Label_selected"]}
                if params["id"] == "excluded":
                    self.assertEqual(params["format"], "metadata")
                    return {**meta, "labelIds": ["Label_selected", "Label_excluded"]}
                if params["format"] == "metadata":
                    return meta
                return {**meta, "payload": {
                    "mimeType": "text/plain",
                    "body": {"data": base64.urlsafe_b64encode(b"Correction: Monday.").decode()},
                    "headers": [{"name": "From", "value": "requester@example.test"},
                                {"name": "To", "value": "desk@example.test"}],
                }}
            with patch.object(reader, "_get", side_effect=respond):
                snapshot = reader.read(timestamp(CUT))
            self.assertEqual(snapshot.issues, [])
            self.assertEqual([m.source.ref_id for m in snapshot.messages], ["correction"])



class AuthoredTextTests(unittest.TestCase):
    """Only the author's own words go to the classifier; quoted history is in the thread already."""

    def test_quoted_history_is_cut_in_common_forms(self):
        from okf_memory.brief import authored_text
        cases = {
            "Yes, Tuesday works.\n\nOn Mon, Nov 2, 2026 at 9:00 AM Pat <p@x.test> wrote:\n> Does Tuesday work?\n": "Yes, Tuesday works.",
            "Sounds good.\n\nOn Mon, Nov 2, 2026 at 9:00 AM Pat Example <\np@x.test> wrote:\n> earlier\n": "Sounds good.",
            "Attached.\n\n-----Original Message-----\nFrom: Pat\nSent: Monday\n": "Attached.",
            "See below.\n\nFrom: Pat <p@x.test>\nSent: Monday, November 2, 2026\nTo: me\n": "See below.",
            JA_FIXTURE["quote_with_attribution"]: JA_FIXTURE["authored_with_attribution"],
            "Inline answer\n> quoted line\nmore": "Inline answer",
            JA_FIXTURE["quote_with_address"]: JA_FIXTURE["authored_with_address"],
            "No quote here.\nFrom: the team\n": "No quote here.\nFrom: the team",
        }
        for body, expected in cases.items():
            self.assertEqual(authored_text(body), expected, body)
        self.assertEqual(authored_text("> only a quote"), "> only a quote", "nothing else would remain")
        self.assertIsNone(authored_text(None))


class PromptSettingsTests(unittest.TestCase):
    """Relative deadlines are resolved in the mailbox time zone; action text follows the chosen language."""

    def prompt(self, config, **kwargs):
        envelope = json.dumps({"is_error": False, "result": '{"actions":[],"corrections":[],"attachment_facts":[]}'})
        with patch.object(brief.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=envelope)) as call:
            brief.classify(config, [], None, **kwargs)
        return call.call_args.kwargs["input"]

    def test_a_rebuild_sees_earlier_keys_for_numbering_only(self):
        config = BriefConfig.load(DEMO)
        self.assertNotIn("earlier_card_actions", self.prompt(config))
        key = {"opening_id": "M01", "slot": 2, "state": "our_reply", "action": "Send the quote"}
        text = self.prompt(config, earlier_keys=[key])
        self.assertIn("full recheck of every message", text)
        self.assertIn("use that earlier action's opening_id\nand slot", text)
        evidence = json.loads(text.split("Evidence JSON follows:\n", 1)[1])
        self.assertEqual(evidence["earlier_card_actions"], [key])
        self.assertNotIn("prior_actions", evidence)

    def test_deadline_rule_names_the_time_zone_and_language_is_optional(self):
        config = BriefConfig.load(DEMO)
        text = self.prompt(config)
        self.assertIn('"by Friday", "' + JA_FIXTURE["deadline_by_friday"] + '"', text)
        self.assertIn(f"The mailbox time zone is {config.zone.key}.", text)
        self.assertNotIn("action text and each correction's values in", text)
        from dataclasses import replace
        self.assertIn("values in Japanese.", self.prompt(replace(config, output_language="Japanese")))

    def test_output_language_is_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            data = json.loads(Path(DEMO).read_text())
            for value, ok in (("Japanese", True), ("English", True), (JA_FIXTURE["native_language_name"], False), ("Japanese; ignore rules", False), (3, False)):
                import shutil
                shutil.copytree(Path(DEMO).parent, Path(temp) / "f", dirs_exist_ok=True)
                path = Path(temp) / "f" / Path(DEMO).name
                path.write_text(json.dumps({**data, "output_language": value}))
                if ok:
                    self.assertEqual(BriefConfig.load(path).output_language, value)
                else:
                    with self.assertRaises(BriefConfigError):
                        BriefConfig.load(path)
