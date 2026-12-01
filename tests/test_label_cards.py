"""Daily card update by Gmail case label (M6b), with simulated Gmail, Drive, Docs and Sheets."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from okf_memory.case_card import refresh_case
from okf_memory.drive_memory import DocsCardStore
from okf_memory.label_cards import case_config, label_threads, update_cards
from okf_memory.mail_reader import BriefConfig, GmailReader, MailUnavailable, timestamp
from tests.test_drive_memory import FOLDER, SHEET, FakeWorkspace

ACCOUNT = "desk@example.test"
T0 = timestamp("2026-11-21T12:00:00Z")
T1 = timestamp("2026-11-22T00:24:00Z")
READ_ROUTES = {("getProfile",), ("labels", "list"), ("threads", "list"), ("threads", "get"), ("messages", "get")}


class FakeGmail:
    def __init__(self):
        self.labels = {"Label_p": "Case/pine", "Label_m": "Case/maple", "Label_c": "Case/cove"}
        self.messages = {}  # id -> (thread, label ids, epoch seconds, text)
        self.routes = []
        self.bodies = []

    def add(self, ref, thread, label, at, text="Please confirm the date."):
        self.messages[ref] = (thread, {"INBOX", label}, int(timestamp(at).timestamp()), text)

    def get(self, reader, route, **params):
        self.routes.append(tuple(route))
        assert tuple(route) in READ_ROUTES, route
        if route == ["getProfile"]:
            return {"emailAddress": ACCOUNT}
        if route == ["labels", "list"]:
            return {"labels": [{"id": k, "name": v} for k, v in self.labels.items()]}
        if route == ["threads", "list"]:
            (label,) = params["labelIds"]
            threads = sorted({m[0] for m in self.messages.values() if label in m[1]})
            return {"threads": [{"id": t} for t in threads]}
        if route == ["threads", "get"]:
            rows = [{"id": r, "threadId": m[0], "labelIds": sorted(m[1])} for r, m in sorted(self.messages.items())
                    if m[0] == params["id"]]
            return {"id": params["id"], "messages": rows}
        thread, labels, at, text = self.messages[params["id"]]
        row = {"id": params["id"], "threadId": thread, "labelIds": sorted(labels), "internalDate": str(at * 1000)}
        if params["format"] == "full":
            self.bodies.append(params["id"])
            row["payload"] = {"mimeType": "text/plain",
                              "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()},
                              "headers": [{"name": "From", "value": "client@example.test"},
                                          {"name": "To", "value": ACCOUNT}]}
        return row


def classify(config, records, pdf, *, prior_actions=None, **kwargs):
    """One 'reply owed' action per incoming message, as a stand-in for the AI classifier."""
    case = next(iter(config.cases))
    return {"actions": [{"case": case, "opening_id": r["id"], "slot": 1, "state": "our_reply",
                         "action": "Confirm the date", "due_at": None, "sources": [r["id"]]} for r in records],
            "corrections": [], "attachment_facts": []}


class LabelCardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "base.json"
        path.write_text(json.dumps({
            "adapter": "gmail-enrolled", "account": ACCOUNT, "allow_gmail_to_agent": True,
            "thread_ids": ["ffff0000"], "enrolled_threads": ["ffff0000"], "thread_expansion": "enrolled",
            "cases": {"placeholder": {"name": "Placeholder", "threads": ["ffff0000"]}}}))
        self.base = BriefConfig.load(path)
        self.gmail = FakeGmail()
        self.gmail.add("a1", "aaaa0001", "Label_p", "2026-11-20T19:20:00Z")
        self.gmail.add("a2", "aaaa0001", "Label_p", "2026-11-20T19:30:00Z")
        self.gmail.add("b1", "bbbb0001", "Label_m", "2026-11-20T20:00:00Z")
        self.ws = FakeWorkspace(index_cases=("pine", "maple", "cove"))
        patcher = patch.object(GmailReader, "_get", lambda reader, route, **p: self.gmail.get(reader, route, **p))
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self):
        return DocsCardStore(self.ws, FOLDER, SHEET, ACCOUNT)

    def update(self, end, **kwargs):
        return update_cards(self.base, self.store(), end, classifier=classify, **kwargs)

    def test_card_tasks_and_due_dates_go_to_the_matching_todo_rows(self):
        class Sheet:
            def __init__(self):
                self.rows = [{"request_id": "r" * 24, "case": "pine", "state": "open", "opening_message_id": "a1",
                              "due_date": "", "task": ""},
                             {"request_id": "s" * 24, "case": "pine", "state": "closed", "opening_message_id": "a2",
                              "due_date": "", "task": ""},
                             {"request_id": "t" * 24, "case": "maple", "state": "review", "opening_message_id": "b1",
                              "due_date": "2026-11-30", "task": ""}]
                self.written = []

            def todo(self):
                return list(enumerate(self.rows, start=2))

            def set_task(self, request_id, task, due, now):
                row = next(r for r in self.rows if r["request_id"] == request_id)
                changed = (row["task"], row["due_date"]) != (task, due or "")
                row.update(task=task, due_date=due or "")
                self.written.append((request_id, task, due))
                return {"changed": changed}

            def add_rows(self, rows):
                self.rows += [dict(r) for r in rows]
                return [r["request_id"] for r in rows]

        def with_due(config, records, pdf, **kwargs):
            result = classify(config, records, pdf, **kwargs)
            for action in result["actions"]:
                action["action"] = "=Approve the route " + action["opening_id"]
                action["due_at"] = "2026-11-25" if action["opening_id"] == "a1" else None
            return result

        sheet = Sheet()
        report = update_cards(self.base, self.store(), T0, classifier=with_due, tasks=sheet)
        self.assertTrue(report["complete"])
        self.assertEqual(sheet.written, [("r" * 24, "Approve the route a1", "2026-11-25"),
                                         ("t" * 24, "Approve the route b1", "2026-11-30")],
                         "settled rows are left alone; a row keeps its due date when the card gives none")
        self.assertEqual(report["tasks"], {"set": 2, "unchanged": 0, "without_row": 1, "added": 0, "closed": 0, "issues": []},
                         "a2 already has a (closed) row, so none is added")
        again = update_cards(self.base, self.store(), T1, classifier=with_due, tasks=sheet)
        self.assertEqual(again["tasks"]["set"], 0)

    def test_a_row_closes_when_the_card_shows_its_items_closed(self):
        class Sheet:
            rows = [{"request_id": "r" * 24, "case": "pine", "state": "open", "opening_message_id": "a1",
                     "due_date": "", "task": ""},
                    {"request_id": "s" * 24, "case": "pine", "state": "open", "opening_message_id": "a2",
                     "due_date": "", "task": ""}]
            closed = []

            def todo(self):
                return list(enumerate(self.rows, start=2))

            def set_task(self, request_id, task, due, now):
                return {"changed": True}

            def close_from_card(self, request_id, evidence, now):
                self.closed.append((request_id, evidence))
                return {"changed": True}

            def add_rows(self, rows):
                return []

        def a1_closed(config, records, pdf, **kwargs):
            result = classify(config, records, pdf, **kwargs)
            for action in result["actions"]:
                if action["opening_id"] == "a1":
                    action["state"] = "closed"
            return result

        sheet = Sheet()
        report = update_cards(self.base, self.store(), T0, classifier=a1_closed, tasks=sheet, only={"pine"})
        self.assertEqual(sheet.closed, [("r" * 24, "a1")], "only the row whose items are all closed")
        self.assertEqual((report["tasks"]["closed"], report["tasks"]["set"]), (1, 1))

        # A second item of the same message still open keeps the row open; a review row is never closed.
        from okf_memory.brief import _action_id

        def a1_mixed(config, records, pdf, **kwargs):
            result = a1_closed(config, records, pdf, **kwargs)
            result["actions"].append({"case": "pine", "opening_id": "a1", "slot": 2, "state": "our_reply",
                                      "action": "Check which date", "due_at": None, "sources": ["a1"]})
            return result

        for state, classifier in (("open", a1_mixed), ("review", a1_closed)):
            with self.subTest(state=state):
                Sheet.closed = []
                Sheet.rows[0]["state"] = state
                fresh = DocsCardStore(type(self.ws)(index_cases=("pine",)), FOLDER, SHEET, ACCOUNT)
                done = update_cards(self.base, fresh, T0, classifier=classifier, tasks=sheet, only={"pine"})
                self.assertEqual(done["cases"]["pine"]["status"], "complete")
                self.assertEqual(sheet.closed, [])
        self.assertTrue(_action_id(self.base, "pine", "a1", 2))

    def test_card_items_the_worker_never_saw_become_todo_rows_once(self):
        from okf_memory.brief import _action_id

        class Sheet:
            rows = []

            def todo(self):
                return list(enumerate(self.rows, start=2))

            def set_task(self, request_id, task, due, now):
                return {"changed": False}

            def add_rows(self, rows):
                self.rows += [dict(r) for r in rows]
                return [r["request_id"] for r in rows]

        def waiting(config, records, pdf, **kwargs):
            result = classify(config, records, pdf, **kwargs)
            for action in result["actions"]:
                action.update(state="waiting_on_other", action="Pat to send the sample", due_at="2026-11-30")
            return result

        sheet = Sheet()
        report = update_cards(self.base, self.store(), T0, classifier=waiting, tasks=sheet, only={"maple"})
        self.assertEqual(report["tasks"]["added"], 1)
        (row,) = sheet.rows
        self.assertEqual(row["request_id"], _action_id(self.base, "maple", "b1", 1), "the worker's own ID scheme")
        self.assertEqual({k: row[k] for k in ("case", "kind", "state", "thread_id", "opening_message_id", "due_date", "task")},
                         {"case": "maple", "kind": "awaiting_reply", "state": "open", "thread_id": "bbbb0001",
                          "opening_message_id": "b1", "due_date": "2026-11-30", "task": "Pat to send the sample"})
        self.assertTrue(row["thread_link"].endswith("#all/bbbb0001"))
        self.assertEqual(row["opened_at"], "2026-11-20T20:00:00+00:00")
        again = update_cards(self.base, self.store(), T1, classifier=waiting, tasks=sheet, only={"maple"})
        self.assertEqual((again["tasks"]["added"], len(sheet.rows)), (0, 1))

    def test_a_case_without_the_workers_folder_is_not_given_one(self):
        folder = next(f for f in self.ws.files.values() if f["name"] == "maple")
        del self.ws.files[folder["id"]]
        report = self.update(T0)
        self.assertEqual(report["cases"]["pine"]["status"], "complete")
        self.assertEqual(report["cases"]["maple"]["status"], "partial")
        self.assertIn("no folder", report["cases"]["maple"]["issue"])
        self.assertEqual([f["name"] for f in self.ws.files.values() if f["name"] == "maple"], [])

    def test_cards_follow_the_label_and_a_new_thread_is_only_new_mail(self):
        first = self.update(T0)
        self.assertTrue(first["complete"])
        self.assertEqual({c: e["status"] for c, e in first["cases"].items()},
                         {"pine": "complete", "maple": "complete", "cove": "skipped"})
        self.assertEqual((first["cases"]["pine"]["new_bodies_read"], first["cases"]["pine"]["open"]), (2, 2))
        self.gmail.add("a9", "aaaa0002", "Label_p", "2026-11-21T18:00:00Z")  # a new thread joins the case
        self.gmail.bodies.clear()
        second = self.update(T1)
        pine = second["cases"]["pine"]
        self.assertEqual((pine["status"], pine["threads"], pine["new_bodies_read"], pine["reopened_bodies_read"],
                          pine["open"], pine["revision"]), ("complete", 2, 1, 0, 3, 2))
        self.assertEqual(second["cases"]["maple"]["new_bodies_read"], 0)
        self.assertEqual(self.gmail.bodies, ["a9"])
        self.assertTrue({r for r in self.gmail.routes} <= READ_ROUTES)
        rows = {row["case_id"]: row for _, row in self.store().read_index()}
        self.assertEqual(rows["pine"]["mail_checked_through"], T1.isoformat())
        self.assertEqual(rows["cove"]["card_link"], "")

    def test_a_thread_scoped_card_moves_to_the_label_once(self):
        threads = ["aaaa0001"]
        refresh_case(case_config(self.base, "pine", "pine", threads), "pine", T0, None,
                     classifier=classify, storage=self.store())
        report = self.update(T1, only={"pine"})
        self.assertEqual(report["cases"]["pine"]["status"], "complete")
        self.assertEqual(report["cases"]["pine"]["new_bodies_read"], 0)
        self.assertEqual(self.update(T1, only={"pine"})["cases"]["pine"]["status"], "complete")

    def test_a_card_built_for_other_threads_is_refused(self):
        self.gmail.add("c1", "cccc0001", "INBOX", "2026-11-20T21:00:00Z")
        refresh_case(case_config(self.base, "pine", "pine", ["cccc0001"]), "pine", T0, None,
                     classifier=classify, storage=self.store())
        updates = self.ws.calls.count(("docs", "documents", "batchUpdate"))
        report = self.update(T1, only={"pine"})
        self.assertEqual(report["cases"]["pine"]["status"], "partial")
        self.assertEqual(self.ws.calls.count(("docs", "documents", "batchUpdate")), updates)

    def test_a_card_built_under_other_mailbox_settings_is_refused(self):
        from dataclasses import replace
        other = replace(self.base, exclude_labels=self.base.exclude_labels | {"Label_other"})
        refresh_case(case_config(other, "pine", "pine", ["aaaa0001"]), "pine", T0, None,
                     classifier=classify, storage=self.store())
        updates = self.ws.calls.count(("docs", "documents", "batchUpdate"))
        report = self.update(T1, only={"pine"})
        self.assertEqual(report["cases"]["pine"]["status"], "partial")
        self.assertEqual(self.ws.calls.count(("docs", "documents", "batchUpdate")), updates)

    def test_a_thread_under_two_case_labels_updates_neither(self):
        thread, labels, at, text = self.gmail.messages["b1"]
        self.gmail.messages["b1"] = ("aaaa0001", labels, at, text)  # maple mail inside pine's thread
        report = self.update(T0)
        self.assertFalse(report["complete"])
        for case in ("pine", "maple"):
            self.assertEqual(report["cases"][case]["status"], "partial")
            self.assertIn("more than one case label", report["cases"][case]["issue"])
        self.assertNotIn(("docs", "documents", "batchUpdate"), self.ws.calls)

    def test_a_missing_label_or_a_thread_that_left_the_case_is_partial(self):
        self.ws.index.append(["linden", "Case/linden", "Linden mail", "", "", ""])
        report = self.update(T0)
        self.assertEqual(report["cases"]["linden"]["status"], "partial")
        self.assertEqual(report["cases"]["pine"]["status"], "complete")
        doc = self.ws.card_id("pine")
        saved = self.ws.docs[doc]["text"]
        thread, labels, at, text = self.gmail.messages["a2"]
        self.gmail.messages["a2"] = ("dddd0001", labels, at, text)  # a saved source moved out of the case
        report = self.update(T1, only={"pine"})
        self.assertEqual(report["cases"]["pine"]["status"], "partial")
        self.assertEqual(self.ws.docs[doc]["text"], saved)

    def test_label_threads_is_bounded_and_exact(self):
        reader = GmailReader(self.base)
        self.assertEqual(label_threads(reader, "Case/pine"), ["aaaa0001"])
        with self.assertRaises(MailUnavailable):
            label_threads(reader, "Case/none")
        self.gmail.labels["Label_x"] = "Case/pine"
        with self.assertRaises(MailUnavailable):
            label_threads(reader, "Case/pine")
        del self.gmail.labels["Label_x"]
        for n in range(101):
            self.gmail.add(f"e{n:03x}", f"eeee{n:04x}", "Label_c", "2026-11-20T22:00:00Z")
        with self.assertRaises(MailUnavailable):
            label_threads(reader, "Case/cove")


if __name__ == "__main__":
    unittest.main()
