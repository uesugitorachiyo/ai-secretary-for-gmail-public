"""Head-agent commands over the Secretary spreadsheet (M6a), against a simulated Sheets API."""

import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from okf_memory import secretary_sheet
from okf_memory.drive_memory import ALLOWED_METHODS, INDEX_COLUMNS
from okf_memory.secretary_sheet import NO_REPLY_NEEDED, TODO_COLUMNS, SecretarySheet, SheetError

SHEET = "secretarySheet00001"
NOW = datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)


def todo_row(request, case, kind, state, opened, thread, **extra):
    row = {"request_id": request, "case": case, "kind": kind, "state": state, "counterpart": extra.get("who", "Pat"),
           "thread_link": f"https://mail.example.test/{thread}", "thread_id": thread, "opening_message_id": "m" + request[:4],
           "opened_at": opened, "due_date": extra.get("due", ""), "last_evidence_id": "e" + request[:4],
           "updated_at": extra.get("updated", "2026-11-21T00:00:00.000Z"), "subject": extra.get("subject", ""),
           "counterpart_address": extra.get("address", ""), "snippet": extra.get("snippet", ""), "task": extra.get("task", "")}
    return [row[column] for column in TODO_COLUMNS]


class FakeSheets:
    def __init__(self, rows):
        self.tabs = {"Control": [["key", "value"], ["enabled", "TRUE"]], "ToDo": [list(TODO_COLUMNS)] + rows,
                     "Index": [list(INDEX_COLUMNS),
                               ["cedar", "Case/Cedar", "Cedar mail", "https://docs.example.test/cedar", "t", "2026-11-22T00:24:00Z"],
                               ["willow", "Case/Willow", "Willow mail", "", "", ""]]}
        self.calls = []
        self.on_get = None

    def call(self, method, params, body=None):
        method = tuple(method)
        assert method in ALLOWED_METHODS and method[0] == "sheets", method
        assert params["spreadsheetId"] == SHEET
        self.calls.append((method, params.get("range")))
        if method == ("sheets", "spreadsheets", "get"):
            return {"sheets": [{"properties": {"title": tab}} for tab in self.tabs]}
        if method[-1] == "get":
            tab, span = params["range"].split("!")
            assert span == {"ToDo": "A1:P", "Index": "A1:F", "Control": "A1:B", "RoutingPolicy": "A1:E",
                            "RoutingCommands": "A1:G"}[tab]
            if self.on_get and tab == "ToDo":
                self.on_get(len([c for c in self.calls if c[0][-1] == "get" and (c[1] or "").startswith("ToDo!")]))
            return {"values": [list(row) for row in self.tabs[tab]]}
        assert params["valueInputOption"] == "RAW"
        if method[-1] == "append":
            assert params["range"] in ("ToDo!A1", "RoutingCommands!A1") and params["insertDataOption"] == "INSERT_ROWS"
            self.tabs[params["range"].split("!")[0]] += [list(row) for row in body["values"]]
            return {}
        tab, cell = params["range"].split("!")
        column, row = re.fullmatch(r"([A-Z])(\d+)", cell).groups()
        self.tabs[tab][int(row) - 1][ord(column) - ord("A")] = body["values"][0][0]
        return {}

    def writes(self):
        return [c for c in self.calls if c[0][-1] == "update"]


R = {name: (name * 24)[:24] for name in "abcdef"}


def world():
    return FakeSheets([
        todo_row(R["a"], "cedar", "reply_needed", "open", "2026-11-21T20:46:00Z", "t-cedar-01", who="Cedar desk"),
        todo_row(R["b"], "willow", "reply_needed", "open", "2026-11-15T09:00:00Z", "t-willow-1", due="2026-11-25"),
        todo_row(R["c"], "willow", "awaiting_reply", "open", "2026-11-18T09:00:00Z", "t-willow-2"),
        todo_row(R["d"], "cedar", "reply_needed", "review", "2026-11-20T10:00:00Z", "t-cedar-01"),
        todo_row(R["e"], "cedar", "reply_needed", "closed", "2026-11-10T10:00:00Z", "t-cedar-01"),
        todo_row(R["f"], "willow", "awaiting_reply", NO_REPLY_NEEDED, "2026-11-01T10:00:00Z", "t-willow-3"),
    ])


class SecretarySheetTests(unittest.TestCase):
    def test_morning_list_groups_orders_and_ages_without_writing(self):
        ws = world()
        report = SecretarySheet(ws, SHEET).morning_list(NOW)
        self.assertEqual([i["request_id"] for i in report["owed"]], [R["b"], R["a"]])
        self.assertEqual([i["request_id"] for i in report["awaited"]], [R["c"]])
        self.assertEqual([i["request_id"] for i in report["review"]], [R["d"]])
        self.assertEqual(report["summary"], {"owed": 2, "awaited": 1, "review": 1})
        willow, cedar = report["owed"]
        self.assertEqual((willow["age_days"], willow["reminder"], willow["due_date"]),
                         (7, "over 5 days: offer to draft a nudge", "2026-11-25"))
        self.assertEqual((report["awaited"][0]["age_days"], report["awaited"][0]["reminder"]), (4, "over 3 days"))
        self.assertEqual((cedar["age_days"], cedar["reminder"], cedar["counterpart"]), (0, None, "Cedar desk"))
        self.assertEqual(cedar["card_link"], "https://docs.example.test/cedar")
        self.assertIsNone(willow["card_link"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(ws.writes(), [])
        self.assertEqual(SecretarySheet(world(), SHEET).morning_list(NOW), report)  # deterministic

    def test_each_group_is_oldest_first_whatever_the_sheet_order(self):
        ws = FakeSheets([todo_row(R["c"], "cedar", "reply_needed", "open", "2026-11-19T00:00:00Z", "t-cedar-01"),
                         todo_row(R["a"], "cedar", "reply_needed", "open", "2026-11-21T00:00:00Z", "t-cedar-01"),
                         todo_row(R["b"], "cedar", "reply_needed", "open", "2026-11-17T00:00:00Z", "t-cedar-01"),
                         todo_row(R["d"], "cedar", "reply_needed", "open", "2026-11-19T00:00:00Z", "t-cedar-02")])
        report = SecretarySheet(ws, SHEET).morning_list(NOW)
        self.assertEqual([i["request_id"] for i in report["owed"]], [R["b"], R["c"], R["d"], R["a"]])

    def test_reminder_steps_follow_three_and_five_days(self):
        for opened, expected in (("2026-11-19T16:00:01Z", None), ("2026-11-19T16:00:00Z", "over 3 days"),
                                 ("2026-11-17T16:00:00Z", "over 5 days: offer to draft a nudge")):
            ws = FakeSheets([todo_row(R["a"], "cedar", "reply_needed", "open", opened, "t-cedar-01")])
            self.assertEqual(SecretarySheet(ws, SHEET).morning_list(NOW)["owed"][0]["reminder"], expected)

    def test_unreadable_rows_are_reported(self):
        ws = FakeSheets([todo_row(R["a"], "cedar", "reply_needed", "open", "yesterday", "t-cedar-01"),
                         todo_row(R["b"], "cedar", "mystery", "open", "2026-11-20T00:00:00Z", "t-cedar-01")])
        report = SecretarySheet(ws, SHEET).morning_list(NOW)
        self.assertEqual(report["issues"], ["ToDo row 2 has no readable opening time.", "ToDo row 3 has an unknown kind."])
        self.assertIsNone(report["owed"][0]["age_days"])
        ws.tabs["ToDo"][0][3] = "status"
        with self.assertRaises(secretary_sheet.StorageInconsistentError):
            SecretarySheet(ws, SHEET).morning_list(NOW)

    def test_lookup_resolves_notice_and_digest_lines(self):
        sheet = SecretarySheet(world(), SHEET)
        notice = "For the agent: case cedar · Cedar desk · 2026-11-21 · thread t-cedar-01"
        found = sheet.lookup(notice, NOW)
        self.assertEqual(found["case"], "cedar")
        self.assertEqual([r["request_id"] for r in found["requests"]], [R["d"], R["a"], R["e"]])
        self.assertEqual(found["card_link"], "https://docs.example.test/cedar")
        digest = f"• willow · Pat · 7 days (over 3 days) · due 2026-11-25 · request {R['b']}"
        self.assertEqual([r["request_id"] for r in sheet.lookup(digest, NOW)["requests"]], [R["b"]])
        for line, message in (("hello", "no request ID or thread ID"),
                              ("For the agent: case x · y · z · thread t-unknown-9", "No ToDo row matches"),
                              (f"request {'9' * 24}", "No ToDo row matches")):
            with self.assertRaisesRegex(SheetError, message):
                sheet.lookup(line, NOW)
        ws = world()
        ws.tabs["ToDo"][3][6] = "t-cedar-01"  # a willow row on the cedar thread
        with self.assertRaises(SheetError):
            SecretarySheet(ws, SHEET).lookup(notice, NOW)

    def test_no_reply_needed_changes_two_cells_of_one_row_and_stops_listing(self):
        ws = world()
        before = [list(row) for row in ws.tabs["ToDo"]]
        result = SecretarySheet(ws, SHEET).mark_no_reply_needed(R["b"], NOW, "2026-11-21T00:00:00.000Z")
        self.assertEqual([c[1] for c in ws.writes()], ["ToDo!D3", "ToDo!L3"])
        self.assertEqual(result, {"request_id": R["b"], "case": "willow", "previous_state": "open",
                                  "state": NO_REPLY_NEEDED, "updated_at": "2026-11-22T16:00:00.000Z"})
        changed = [(r, c) for r, row in enumerate(ws.tabs["ToDo"]) for c, v in enumerate(row) if v != before[r][c]]
        self.assertEqual(changed, [(2, 3), (2, 11)])
        report = SecretarySheet(ws, SHEET).morning_list(NOW)
        self.assertNotIn(R["b"], [i["request_id"] for i in report["owed"] + report["awaited"] + report["review"]])
        SecretarySheet(ws, SHEET).mark_no_reply_needed(R["d"], NOW)  # review rows too

    def test_no_reply_needed_refuses_unsafe_changes(self):
        cases = [(R["e"], None, "closed"), (R["f"], None, NO_REPLY_NEEDED), ("0" * 24, None, "found 0"),
                 (R["b"], "2026-11-20T00:00:00.000Z", "changed since")]
        for request, expected, message in cases:
            ws = world()
            with self.assertRaisesRegex(SheetError, message):
                SecretarySheet(ws, SHEET).mark_no_reply_needed(request, NOW, expected)
            self.assertEqual(ws.writes(), [])
        ws = world()
        ws.tabs["ToDo"].append(list(ws.tabs["ToDo"][2]))
        with self.assertRaisesRegex(SheetError, "found 2"):
            SecretarySheet(ws, SHEET).mark_no_reply_needed(R["b"], NOW)
        ws = world()

        def worker_writes(gets):
            if gets == 2:
                ws.tabs["ToDo"][2][3] = "closed"
        ws.on_get = worker_writes
        with self.assertRaisesRegex(SheetError, "while it was being marked"):
            SecretarySheet(ws, SHEET).mark_no_reply_needed(R["b"], NOW)
        self.assertEqual(ws.writes(), [])

    def test_set_task_writes_task_due_and_time_of_one_open_row(self):
        ws = world()
        before = [list(row) for row in ws.tabs["ToDo"]]
        result = SecretarySheet(ws, SHEET).set_task(R["a"], "  Choose the approval route and reply  ", "2026-11-28", NOW)
        self.assertEqual(result, {"request_id": R["a"], "case": "cedar", "task": "Choose the approval route and reply",
                                  "due_date": "2026-11-28", "changed": True})
        self.assertEqual([c[1] for c in ws.writes()], ["ToDo!L2", "ToDo!P2", "ToDo!J2"], "updated_at goes first")
        changed = [(r, c) for r, row in enumerate(ws.tabs["ToDo"]) for c, v in enumerate(row) if v != before[r][c]]
        self.assertEqual(changed, [(1, 9), (1, 11), (1, 15)])
        item = SecretarySheet(ws, SHEET).morning_list(NOW)["owed"][1]
        self.assertEqual((item["task"], item["due_date"]), ("Choose the approval route and reply", "2026-11-28"))
        self.assertIn("  To do: Choose the approval route and reply", secretary_sheet._text(SecretarySheet(ws, SHEET).morning_list(NOW)))
        writes = len(ws.writes())
        again = SecretarySheet(ws, SHEET).set_task(R["a"], "Choose the approval route and reply", "2026-11-28", NOW)
        self.assertEqual((again["changed"], len(ws.writes())), (False, writes), "the same task writes nothing")
        SecretarySheet(ws, SHEET).set_task(R["d"], "Check which proof is meant", None, NOW)  # review rows too
        self.assertEqual(ws.tabs["ToDo"][4][9], "")

    def test_set_task_refuses_unsafe_values_and_settled_rows(self):
        bad = [(R["e"], "Reply", None, "closed"), (R["f"], "Reply", None, NO_REPLY_NEEDED), ("0" * 24, "Reply", None, "found 0"),
               (R["a"], "", None, "1 to 120"), (R["a"], "x" * 121, None, "1 to 120"), (R["a"], "=HYPERLINK(1)", None, "must not start"),
               (R["a"], "Reply", "next Friday", "YYYY-MM-DD")]
        for request, task, due, message in bad:
            ws = world()
            with self.assertRaisesRegex(SheetError, message):
                SecretarySheet(ws, SHEET).set_task(request, task, due, NOW)
            self.assertEqual(ws.writes(), [])
        ws = world()

        def worker_writes(gets):
            if gets == 2:
                ws.tabs["ToDo"][1][15] = "worker rewrote the row"
        ws.on_get = worker_writes  # the read-back finds another task
        with self.assertRaisesRegex(SheetError, "changed while its task was written"):
            SecretarySheet(ws, SHEET).set_task(R["a"], "Reply with the quote", None, NOW)

    def test_close_from_card_closes_only_open_rows_and_cites_the_mail(self):
        ws = world()
        result = SecretarySheet(ws, SHEET).close_from_card(R["a"], "abc123def", NOW)
        self.assertEqual(result["changed"], True)
        self.assertEqual([c[1] for c in ws.writes()], ["ToDo!L2", "ToDo!D2", "ToDo!K2"])
        self.assertEqual((ws.tabs["ToDo"][1][3], ws.tabs["ToDo"][1][10]), ("closed", "card:abc123def"))
        self.assertFalse(SecretarySheet(ws, SHEET).close_from_card(R["e"], "abc123def", NOW)["changed"])
        with self.assertRaises(SheetError):
            SecretarySheet(ws, SHEET).close_from_card(R["b"], "=bad", NOW)

    def test_add_rows_appends_only_new_open_rows(self):
        ws = world()
        new = dict(zip(TODO_COLUMNS, todo_row("9" * 24, "cedar", "awaiting_reply", "open", "2026-10-01T00:00:00Z", "t-old-1")))
        again = dict(zip(TODO_COLUMNS, ws.tabs["ToDo"][1]))
        self.assertEqual(SecretarySheet(ws, SHEET).add_rows([new, again]), ["9" * 24])
        self.assertEqual(ws.tabs["ToDo"][-1][0], "9" * 24)
        self.assertEqual(SecretarySheet(ws, SHEET).add_rows([new]), [], "already there")
        for bad in ({**new, "request_id": "8" * 24, "state": "closed"}, {**new, "request_id": "7" * 24, "task": "=1+1"}):
            with self.assertRaises(SheetError):
                SecretarySheet(ws, SHEET).add_rows([bad])

    def test_subjects_show_as_written_and_old_sheets_still_read(self):
        ws = FakeSheets([todo_row(R["a"], "cedar", "reply_needed", "open", "2026-11-21T20:46:00Z", "t-cedar-01",
                                  subject="Interview scheduling", address="pat@example.test", snippet="What time works for you next week?")])
        sheet = SecretarySheet(ws, SHEET)
        item = sheet.morning_list(NOW)["owed"][0]
        self.assertEqual((item["subject"], item["counterpart_address"], item["snippet"]),
                         ("Interview scheduling", "pat@example.test", "What time works for you next week?"))
        self.assertIn("- [cedar] Interview scheduling — Pat · 0 day(s)", secretary_sheet._text(sheet.morning_list(NOW)))
        paste = f'Paste to Claude: About "Interview scheduling" in cedar (Pat · Nov 21 · thread t-cedar-01 · request {R["a"]})'
        self.assertEqual(sheet.lookup(paste, NOW)["requests"][0]["subject"], "Interview scheduling")
        # A sheet from before the three columns were added reads, with those fields empty.
        for row in ws.tabs["ToDo"]:
            del row[12:]
        old = SecretarySheet(ws, SHEET).morning_list(NOW)["owed"][0]
        self.assertEqual((old["subject"], old["counterpart_address"]), (None, None))
        self.assertIn("(subject not recorded)", secretary_sheet._text(SecretarySheet(ws, SHEET).morning_list(NOW)))
        ws.tabs["ToDo"][0][:12] = ws.tabs["ToDo"][0][:11]
        with self.assertRaises(secretary_sheet.StorageInconsistentError):
            SecretarySheet(ws, SHEET).morning_list(NOW)

    def test_command_line_reads_by_default(self):
        ws = world()
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "docs.json"
            config.write_text(json.dumps({"sheet_id": SHEET, "gws_config_dir": temp, "folder_id": "x" * 12}))
            with patch.object(secretary_sheet, "GWSWorkspace", lambda _dir: ws), \
                    patch("sys.stdout.write") as out:
                code = secretary_sheet.main(["--docs-config", str(config), "--as-of", "2026-11-22T16:00:00Z",
                                             "morning", "--format", "text"])
            text = "".join(call.args[0] for call in out.call_args_list)
            self.assertEqual(code, 0)
            self.assertIn("Replies you owe, oldest first (2)", text)
            self.assertIn("over 5 days: offer to draft a nudge", text)
            self.assertEqual(ws.writes(), [])
            with patch.object(secretary_sheet, "GWSWorkspace", lambda _dir: ws), patch("sys.stderr.write"):
                self.assertEqual(secretary_sheet.main(["--docs-config", str(config), "lookup", "--line", "x"]), 2)


if __name__ == "__main__":
    unittest.main()


def test_enrolled_suppression_stages_a_command_and_missing_fence_fails_closed():
    ws = world()
    ws.tabs["Control"].append(["notification_writer", "worker_v2"])
    ws.tabs["RoutingCommands"] = []
    sheet = SecretarySheet(ws, SHEET)
    result = sheet.mark_no_reply_needed(R["a"], NOW)
    assert result["status"] == "queued"
    assert sheet.todo()[0][1]["state"] == "open"
    assert ws.tabs["RoutingCommands"][0][:3] == [result["command_id"], "suppress", R["a"]]
    assert ws.writes() == []
    ws.tabs["Control"].pop()
    with unittest.TestCase().assertRaisesRegex(SheetError, "fence is missing"):
        sheet.mark_no_reply_needed(R["a"], NOW)
    assert ws.writes() == []


def test_calendar_meeting_cli_links_one_request_and_preserves_the_local_report(tmp_path, capsys, monkeypatch):
    ws = world()
    ws.tabs["Control"].append(["notification_writer", "worker_v2"])
    ws.tabs["RoutingCommands"] = [["command_id", "action", "request_id", "expected", "payload", "state", "updated_at"]]
    conf = tmp_path / "fictional-docs.json"
    conf.write_text(json.dumps({"sheet_id": SHEET, "gws_config_dir": str(tmp_path)}))
    event_file = tmp_path / "event.json"
    event = {"id": "fixtureevent01", "status": "confirmed", "start": {"dateTime": "2026-11-22T07:59:00-08:00"},
             "end": {"dateTime": "2026-11-22T08:01:00-08:00"}, "summary": "Private title", "attendees": ["fixture@example.test"]}
    event_file.write_text(json.dumps(event))
    monkeypatch.setattr(secretary_sheet, "GWSWorkspace", lambda _path: ws)
    sheet = SecretarySheet(ws, SHEET)
    revision = sheet.lookup("request " + R["a"], NOW)["requests"][0]["updated_at"]
    args = ["--docs-config", str(conf)]
    command = args + ["set-calendar-meeting", "--request-id", R["a"], "--expected-updated-at", revision]
    source = ["--calendar-id", "calendar@example.test", "--event-id", event["id"], "--event-json", str(event_file)]
    assert secretary_sheet.main(command + source) == 0
    submitted = json.loads(capsys.readouterr().out)
    saved = ws.tabs["RoutingCommands"][-1]
    assert saved[:4] == [submitted["command_id"], "calendar_meeting", R["a"], revision]
    assert json.loads(saved[4]) == {
        "ends_at": "2026-11-22T16:01:00.000Z",
        "event_key": secretary_sheet.sha256(b'["calendar@example.test","fixtureevent01"]').hexdigest(),
    }
    saved[5:] = ["applied", "2026-11-22T16:01:00.000Z"]
    assert secretary_sheet.main(args + ["calendar-meeting-status", "--command-id", submitted["command_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "applied"
    after_end = datetime(2026, 11, 23, tzinfo=timezone.utc)
    assert R["a"] in {item["request_id"] for item in sheet.morning_list(after_end)["owed"]}
    assert secretary_sheet.main(command + ["--clear"]) == 0
    assert json.loads(ws.tabs["RoutingCommands"][-1][4]) == {"event_key": None, "ends_at": None}
    bad_events = [
        {**event, "id": "another"}, {**event, "status": "cancelled"}, {**event, "endTimeUnspecified": True},
        {**event, "end": {"date": "2026-11-22"}}, {**event, "end": {"dateTime": "2026-11-22T08:01:00"}},
        {**event, "end": event["start"]}, {**event, "end": {"dateTime": "2026-11-22T08:01:00-08:99"}},
    ]
    for bad in bad_events:
        event_file.write_text(json.dumps(bad))
        assert secretary_sheet.main(command + source) == 2
    assert len(ws.tabs["RoutingCommands"]) == 3
    assert ws.writes() == []


def test_chat_reminders_require_enabled_current_worker_and_explicit_scope(tmp_path, capsys, monkeypatch):
    ws = world()
    ws.tabs["Control"].append(["notification_writer", "worker_v2"])
    policy = {"audiences": {"owner": {"selection": {"channel": "slack"}}}}
    ws.tabs["RoutingPolicy"] = [
        ["revision", "activated_at", "cutoff", "audit", "policy"], ["1", "", "", "", json.dumps(policy)]
    ]
    ws.tabs["RoutingCommands"] = [
        ["command_id", "action", "request_id", "expected", "payload", "state", "updated_at"]
    ]
    conf = tmp_path / "fictional-docs.json"
    conf.write_text(json.dumps({"sheet_id": SHEET, "gws_config_dir": str(tmp_path)}))
    monkeypatch.setattr(secretary_sheet, "GWSWorkspace", lambda path: ws)
    args = ["--docs-config", str(conf)]
    assert secretary_sheet.main(args + ["pause-reminders", "--all", "--expected-revision", "1"]) == 2
    assert len(ws.tabs["RoutingCommands"]) == 1
    assert "not enabled" in capsys.readouterr().err
    policy["reminders"] = {"global": None, "cases": {}}
    ws.tabs["RoutingPolicy"].append(["2", "", "", "", json.dumps(policy)])
    assert secretary_sheet.main(args + ["routing-status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["configured_routes"] == {"owner": "slack"} and status["chat_controls_enabled"]
    assert secretary_sheet.main(args + ["pause-reminders", "--case-id", "unknown", "--expected-revision", "2"]) == 2
    assert secretary_sheet.main(args + ["resume-reminders", "--case-id", "", "--expected-revision", "2"]) == 2
    assert secretary_sheet.main(args + ["pause-reminders", "--all", "--expected-revision", "1"]) == 2
    assert len(ws.tabs["RoutingCommands"]) == 1
    capsys.readouterr()
    assert secretary_sheet.main(args + ["pause-reminders", "--case-id", "cedar", "--expected-revision", "2"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "queued" and receipt["scope"] == "case"
    saved = ws.tabs["RoutingCommands"][-1]
    assert saved[1:] == ["pause_reminders", "cedar", "2", "{}", "queued", ""]
    assert ws.writes() == []
    saved[5:] = ["applied", "2026-11-22T16:00:00Z"]
    assert secretary_sheet.main(args + ["reminder-command-status", "--command-id", receipt["command_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "applied"

    policy["connections"] = {"owner": {"example-teams": {
        "selection": {"connection": "example-teams", "channel": "teams"}}}}
    ws.tabs["RoutingPolicy"].append(["3", "", "", "", json.dumps(policy)])
    selection = args + ["select-route", "--audience", "owner", "--expected-revision", "3"]
    assert secretary_sheet.main(selection + ["--connection", "unregistered"]) == 2
    assert "approved route registry" in capsys.readouterr().err
    assert secretary_sheet.main(selection + ["--connection", "example-teams"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "queued"
    saved = ws.tabs["RoutingCommands"][-1]
    assert saved[1:] == ["select_route", "owner", "3", '{"connection":"example-teams"}', "queued", ""]
    saved[5:] = ["applied", "2026-11-22T16:00:00Z"]
    assert secretary_sheet.main(args + ["route-command-status", "--command-id", receipt["command_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["connection"] == "example-teams"
    policy["audiences"]["owner"]["selection"] = None
    ws.tabs["RoutingPolicy"].append(["4", "", "", "", json.dumps(policy)])
    assert secretary_sheet.main(args + ["routing-status"]) == 0
    assert json.loads(capsys.readouterr().out)["configured_routes"] == {"owner": "off"}
