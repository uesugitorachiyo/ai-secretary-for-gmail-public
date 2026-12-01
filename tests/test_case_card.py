"""Verify that a resumed card refresh preserves prior source-linked work."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from okf_memory.case_card import build_card_brief, refresh_case
from okf_memory.mail_reader import BriefConfig, EnrolledGmailReader, MailUnavailable, SnapshotReader, timestamp
from okf_memory.models import MemoryCard


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "gmail_brief"
FIRST = timestamp("2026-11-04T08:09:00Z")
SECOND = timestamp("2026-11-04T08:10:00Z")


class CaseCardTests(unittest.TestCase):
    def test_native_refresh_skips_saved_bodies_and_rejects_scope_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "config.json"
            path.write_text(json.dumps({
                "adapter": "gmail-enrolled", "account": "desk@example.test", "allow_gmail_to_agent": True,
                "thread_ids": ["abc"], "enrolled_threads": ["abc"], "thread_expansion": "enrolled",
                "cases": {"pine": {"name": "Pine", "threads": ["abc"]}},
            }))
            config = BriefConfig.load(path)
            labels = ["INBOX"]
            bodies = []
            def request(reader, route, **params):
                if route == ["getProfile"]:
                    return {"emailAddress": config.account}
                if route == ["labels", "list"]:
                    return {"labels": [{"name": "AI Memory / Exclude", "id": "Label_1"}]}
                row = {"id": "af", "threadId": "abc", "labelIds": labels}
                if route == ["threads", "get"]:
                    self.assertEqual(params, {"id": "abc", "format": "minimal"})
                    return {"id": "abc", "messages": [row]}
                self.assertEqual(route, ["messages", "get"])
                row["internalDate"] = str(int(FIRST.timestamp() * 1000))
                if params["format"] == "full":
                    bodies.append(row["id"])
                    row["payload"] = {"mimeType": "text/plain", "body": {"data": "aGk="},
                                      "headers": [{"name": "From", "value": "client@example.test"},
                                                  {"name": "To", "value": config.account}]}
                return row
            def classify(*args, **kwargs):
                return {"actions": [], "corrections": [], "attachment_facts": []}
            with patch.object(EnrolledGmailReader, "_get", request):
                refresh_case(config, "pine", FIRST, root, classifier=classify)
                result = refresh_case(config, "pine", SECOND, root, classifier=classify)
                self.assertEqual(result["connector_messages_received"], 0)
                card = root / "cards" / "pine.md"
                saved = card.read_bytes()
                inventory = EnrolledGmailReader._inventory
                checks = []
                def changed(reader, threads):
                    items = inventory(reader, threads)
                    checks.append(True)
                    return items if len(checks) == 1 else {}
                with patch.object(EnrolledGmailReader, "_inventory", changed):
                    with self.assertRaises(MailUnavailable):
                        refresh_case(config, "pine", SECOND, root, classifier=classify)
                self.assertEqual(card.read_bytes(), saved)
                labels.append("Label_1")
                with self.assertRaises(MailUnavailable):
                    refresh_case(config, "pine", SECOND, root, classifier=classify)
                self.assertEqual(card.read_bytes(), saved)
                self.assertEqual(bodies, ["af"])

    def test_mixed_brief_reads_other_threads_and_marks_an_unverified_card_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text(json.dumps({
                "adapter": "gmail-connector", "account": "desk@example.test", "allow_gmail_to_agent": True,
                "thread_ids": ["abc", "def"], "enrolled_threads": ["abc", "def"], "thread_expansion": "enrolled",
                "cases": {"maple": {"name": "Maple", "threads": ["abc"]}, "pine": {"name": "Pine", "threads": ["def"]}},
            }))
            config = BriefConfig.load(path)
            with (patch("okf_memory.case_card.refresh_case", side_effect=MailUnavailable("Source excluded.")),
                  patch("okf_memory.gmail_connector._fetch", return_value=([], set())) as fetch):
                report = build_card_brief(config, SECOND, "maple", Path(temp))
            fetch.assert_awaited_once_with(config.account, {"def"})
            self.assertEqual(report["coverage"], "partial")
            self.assertIsNone(report["verified_through"])
            self.assertEqual(report["scope"]["case_ids"], ["maple", "pine"])
            self.assertEqual([(r["case"], r["state"]) for r in report["review"]], [("maple", "unknown")])
            self.assertEqual(report["closed"], [])

    def test_upgrade_reopens_legacy_sources_and_archives_the_combined_action(self):
        config = BriefConfig.load(FIXTURE / "demo.json")
        decision = {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "our_reply",
                    "action": "Approve and confirm", "due_at": "2026-11-09", "sources": ["M01", "M04"]}
        acknowledgment = {**decision, "opening_id": "M04", "action": "Acknowledge the change",
                          "due_at": None, "sources": ["M04"]}
        def response(*actions):
            return {"actions": list(actions), "corrections": [], "attachment_facts": []}
        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp)
            refresh_case(config, "atlas", SECOND, store, classifier=lambda *a, **kw: response(decision))
            path = store / "cards" / "atlas.md"
            card = MemoryCard.parse_markdown(path.read_text())
            body = json.loads(card.body_markdown)
            body["version"] = 1
            card.body_markdown = json.dumps(body)
            path.write_text(card.render_markdown())
            original = path.read_bytes()
            with self.assertRaises(MailUnavailable):
                refresh_case(config, "atlas", SECOND, store, classifier=lambda *a, **kw: response(acknowledgment))
            self.assertEqual(path.read_bytes(), original)
            def separate(config, records, pdf, *, prior_actions, earlier_keys):
                self.assertIsNone(prior_actions)
                # The rebuild sees the earlier keys, so an obligation it finds again keeps its opening and slot.
                self.assertEqual([(k["opening_id"], k["slot"]) for k in earlier_keys], [("M01", 1)])
                self.assertEqual([r["id"] for r in records], ["M01", "M03", "M04"])
                return response({**decision, "action": "Approve the estimate"}, acknowledgment)
            result = refresh_case(config, "atlas", SECOND, store, classifier=separate)
            self.assertEqual((result["new_bodies_read"], result["reopened_bodies_read"]), (0, 3))
            self.assertEqual([(a["state"], a["due_at"]) for a in result["actions"]],
                             [("our_reply", "2026-11-09"), ("our_reply", None)])
            saved = path.read_bytes()
            upgraded = json.loads(MemoryCard.parse_markdown(saved.decode()).body_markdown)
            self.assertEqual(upgraded["prior_revisions"][-1]["actions"], body["state"]["actions"])
            replay = refresh_case(config, "atlas", SECOND, store, classifier=lambda *a, **kw: self.fail("replay"))
            self.assertEqual((replay["new_bodies_read"], replay["reopened_bodies_read"]), (0, 0))
            self.assertEqual(path.read_bytes(), saved)

    def test_cli_distinguishes_historical_owner_from_unknown_current_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = root / "fixture"
            shutil.copytree(FIXTURE, fixture)
            config = BriefConfig.load(fixture / "demo.json")
            store = root / "state"
            action = {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "our_reply",
                      "action": "Approve the Atlas estimate", "sources": ["M01"]}
            def initial(*args, **kwargs):
                return {"actions": [action], "corrections": [], "attachment_facts": []}
            refresh_case(config, "atlas", FIRST, store, classifier=initial)
            card = store / "cards" / "atlas.md"
            saved = card.read_bytes()
            manifest_path = fixture / "mailbox.json"
            manifest = json.loads(manifest_path.read_text())

            def partial(as_of, expected_issue):
                result = subprocess.run([sys.executable, "-B", "-m", "okf_memory.case_card",
                                         "--config", str(config.path), "--case", "atlas", "--store", str(store),
                                         "--as-of", as_of], capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 3, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual((report["coverage"], report["current_status"], report["requested_as_of"]),
                                 ("partial", "unknown", as_of))
                self.assertIn(expected_issue, report["issue"])
                self.assertEqual(card.read_bytes(), saved)
                return report["last_verified"]

            late = "2026-11-10T00:00:00Z"
            last = partial(late, "ends before")
            self.assertEqual(last["verified_through"], FIRST.isoformat())
            self.assertEqual(last["actions"][0]["state"], "our_reply")
            self.assertTrue(last["actions"][0]["sources"][0]["url"].endswith("/M01.txt"))
            manifest["verified_from"] = SECOND.isoformat()
            manifest_path.write_text(json.dumps(manifest))
            self.assertEqual(partial(SECOND.isoformat(), "after the previous"), last)
            manifest["messages"][0]["excluded"] = True
            manifest_path.write_text(json.dumps(manifest))
            self.assertIsNone(partial(late, "outside the current scope"))
            manifest["messages"].append(dict(manifest["messages"][0]))
            manifest["messages"][0]["excluded"] = False
            manifest_path.write_text(json.dumps(manifest))
            self.assertIsNone(partial(late, "could not be read"))

    def test_upgrade_recovers_a_replacement_of_an_answered_request_after_closure(self):
        config = BriefConfig.load(FIXTURE / "demo.json")
        closed_at = timestamp("2026-11-05T10:30:00Z")
        actions = [
            {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "closed",
             "action": "Answer the original request", "sources": ["M01", "M03"]},
            {"case": "atlas", "opening_id": "M04", "slot": 1, "state": "closed",
             "action": "Answer the replacement request", "sources": ["M04", "M06"]},
        ]
        correction = {"case": "atlas", "previous_id": "M01", "correction_id": "M04",
                      "previous_value": "Original request", "current_value": "Replacement request"}

        def response(corrections):
            return {"actions": actions, "corrections": corrections, "attachment_facts": []}

        def reconstruct(_config, records, _pdf, *, prior_actions, earlier_keys):
            self.assertIsNone(prior_actions)
            self.assertTrue(earlier_keys)
            self.assertEqual([r["id"] for r in records], ["M01", "M03", "M04", "M06"])
            return response([correction])

        for old_version in (2, 3):  # 3: before relative deadlines and the chosen language
          with self.subTest(old_version=old_version), tempfile.TemporaryDirectory() as temp:
            store = Path(temp)
            refresh_case(config, "atlas", closed_at, store, classifier=lambda *a, **k: response([]))
            path = store / "cards" / "atlas.md"
            card = MemoryCard.parse_markdown(path.read_text())
            body = json.loads(card.body_markdown)
            body["version"] = old_version
            card.body_markdown = json.dumps(body)
            path.write_text(card.render_markdown())

            recovered = refresh_case(config, "atlas", closed_at, store, classifier=reconstruct)
            replay = refresh_case(config, "atlas", closed_at, store,
                                  classifier=lambda *a, **k: self.fail("An unchanged card should not classify again"))

            self.assertEqual(recovered["reopened_bodies_read"], 4)
            self.assertEqual(replay["reopened_bodies_read"], 0)
            self.assertEqual(recovered["revision"], replay["revision"])
            self.assertEqual([a["state"] for a in replay["actions"]], ["closed", "closed"])
            self.assertEqual(replay["corrections"], recovered["corrections"])
            self.assertEqual([s["id"] for s in replay["corrections"][0]["sources"]], ["M01", "M04"])

    def test_restart_applies_correction_once_without_rereading_prior_bodies(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = root / "fixture"
            shutil.copytree(FIXTURE, fixture)
            opening = fixture / "M01.txt"
            opening.write_text(opening.read_text() + "Also send the independent stencil proof.\n")
            config = BriefConfig.load(fixture / "demo.json")
            output = root / "state"
            card_path = output / "cards" / "atlas.md"
            approval = {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "our_reply",
                        "action": "Approve the Atlas estimate", "due_at": "2026-11-06", "sources": ["M01"]}
            proof = {**approval, "slot": 2, "action": "Send the stencil proof", "due_at": None}

            def past_answer(*args, **kwargs):
                return {"actions": [approval, proof], "corrections": [], "attachment_facts": []}

            first = refresh_case(config, "atlas", FIRST, output, classifier=past_answer)
            originals_read = []
            source_path = SnapshotReader._path

            def observe_path(reader, locator):
                originals_read.append(locator)
                return source_path(reader, locator)

            def update_answer(config, records, pdf, *, prior_actions):
                self.assertEqual([row["id"] for row in records], ["M04"])
                self.assertEqual([row["slot"] for row in prior_actions], [1, 2])
                return {"actions": [{**approval, "due_at": "2026-11-09", "sources": ["M01", "M04"]}],
                        "corrections": [{"case": "atlas", "previous_id": "M01", "correction_id": "M04",
                                         "previous_value": "November 6", "current_value": "November 9"}],
                        "attachment_facts": []}

            with patch.object(SnapshotReader, "_path", observe_path):
                second = refresh_case(config, "atlas", SECOND, output, classifier=update_answer)
                saved = card_path.read_bytes()
                with patch("okf_memory.case_card._apply_changes", side_effect=AssertionError("no new evidence")):
                    replay = refresh_case(config, "atlas", SECOND, output)
                self.assertEqual(originals_read, ["M04.txt"])

            self.assertEqual((first["revision"], second["revision"], replay["revision"]), (1, 2, 2))
            self.assertEqual(replay["new_bodies_read"], 0)
            self.assertEqual(second["actions"][1], first["actions"][1])
            self.assertEqual([s["id"] for s in second["corrections"][0]["sources"]], ["M01", "M04"])
            self.assertEqual(card_path.read_bytes(), saved)
            card = MemoryCard.parse_markdown(saved.decode())
            state = json.loads(card.body_markdown)
            self.assertEqual(state["prior_revisions"][0]["actions"][0]["due_at"], "2026-11-06")
            self.assertEqual(card.verified_at, SECOND.isoformat())

            with self.assertRaises(MailUnavailable):
                refresh_case(config, "atlas", timestamp("2026-11-10T00:00:00Z"), output)
            self.assertEqual(card_path.read_bytes(), saved)

    def test_uncertain_incremental_target_is_rechecked_against_the_originals(self):
        config = BriefConfig.load(FIXTURE / "demo.json")
        answered = {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "closed",
                    "action": "Answer the original request", "sources": ["M01", "M03"]}
        replacement = {"case": "atlas", "opening_id": "M04", "slot": 1, "state": "our_reply",
                       "action": "Answer the replacement request", "sources": ["M04"]}

        def answer(actions, corrections=()):
            return {"actions": actions, "corrections": list(corrections), "attachment_facts": []}

        def classify(_config, records, _pdf, *, prior_actions, earlier_keys=None):
            if prior_actions is not None:
                self.assertIsNone(earlier_keys)
                self.assertEqual([r["id"] for r in records], ["M04"])
                self.assertEqual(prior_actions[0]["state"], "closed")
                return answer([{**replacement, "state": "review"}])
            self.assertEqual([r["id"] for r in records], ["M01", "M03", "M04"])
            return answer([answered, replacement], [{"case": "atlas", "previous_id": "M01",
                           "correction_id": "M04", "previous_value": "Original request",
                           "current_value": "Replacement request"}])

        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp)
            refresh_case(config, "atlas", FIRST, store, classifier=lambda *a, **k: answer([answered]))
            result = refresh_case(config, "atlas", SECOND, store, classifier=classify)
            self.assertEqual((result["new_bodies_read"], result["reopened_bodies_read"]), (1, 3))
            self.assertEqual([s["id"] for s in result["corrections"][0]["sources"]], ["M01", "M04"])
