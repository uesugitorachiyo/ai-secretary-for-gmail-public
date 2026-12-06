"""Head-agent commands over the worker's Secretary spreadsheet (M6a).

The worker keeps reply state in the ToDo tab, and the head agent keeps card links in the Index
tab. These commands read those tabs and never read mail bodies. "No reply
needed", made only on the owner's request, changes the state and updated_at cells of one row; the
worker leaves such rows alone, and its notices and digest skip them. "Set task" writes what to do
and the due date of one open row (the task, due_date and updated_at cells), as the daily card update
does from the case card; the worker shows them in its To-Do List tab. Calendar meeting links
are separate commands that affect only the enrolled Slack morning digest.
"""

import argparse
import json
from hashlib import sha256
import re
import sys
from datetime import datetime, timezone

from .drive_memory import INDEX_COLUMNS, GWSWorkspace, StorageInconsistentError, WorkspaceError


TODO_COLUMNS = ("request_id", "case", "kind", "state", "counterpart", "thread_link", "thread_id",
                "opening_message_id", "opened_at", "due_date", "last_evidence_id", "updated_at",
                "subject", "counterpart_address", "snippet", "task")
TODO_REQUIRED = 12  # a sheet made before the subject, address, opening-words and task columns still reads
TASK_MAX = 120
_DUE = re.compile(r"\d{4}-\d{2}-\d{2}")
_EVENT_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")
NO_REPLY_NEEDED = "no_reply_needed"
FIRM_DAYS, NUDGE_DAYS = 3, 5  # the reference video's reminder steps
_DAY = 86400
_REQUEST = re.compile(r"\brequest ([0-9a-f]{24})\b")
_THREAD = re.compile(r"\bthread ([A-Za-z0-9_-]{6,64})\b")


class SheetError(Exception):
    """A request the sheet cannot answer safely; reported, never guessed."""


def _parse_time(value):
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return moment if moment.tzinfo else None


def utc_stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def calendar_meeting_fields(calendar_id, event_id, event):
    """Project an explicitly selected Google Calendar event into private routing fields."""
    if (not calendar_id or calendar_id != calendar_id.strip() or calendar_id == "primary"
            or len(calendar_id) > 254 or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", event_id or "")
            or not isinstance(event, dict) or event.get("id") != event_id):
        raise SheetError("Provide the exact calendar ID and matching Google Calendar event ID.")
    if event.get("status") != "confirmed" or event.get("endTimeUnspecified", False) is not False:
        raise SheetError("Only confirmed events with a definite end can be linked. Clear a canceled meeting's link.")
    times = []
    for key in ("start", "end"):
        part = event.get(key)
        value = part.get("dateTime") if isinstance(part, dict) else None
        if not isinstance(value, str) or not _EVENT_TIME.fullmatch(value):
            raise SheetError("The event needs explicit start and end dateTime values with timezone offsets.")
        moment = _parse_time(value)
        if moment is None:
            raise SheetError("The event has an invalid dateTime.")
        times.append(moment)
    start, end = times
    if end <= start:
        raise SheetError("The event end must come after its start.")
    identity = json.dumps([calendar_id, event_id], ensure_ascii=False, separators=(",", ":"))
    return {"event_key": sha256(identity.encode()).hexdigest(), "ends_at": utc_stamp(end)}


class SecretarySheet:
    def __init__(self, workspace, sheet_id):
        self.workspace = workspace
        self.sheet_id = sheet_id

    def _table(self, tab, columns, required=None):
        last = chr(ord("A") + len(columns) - 1)
        values = self.workspace.call(("sheets", "spreadsheets", "values", "get"), {
            "spreadsheetId": self.sheet_id, "range": f"{tab}!A1:{last}"}).get("values", [])
        header = tuple(values[0]) if values else ()
        needed = required or len(columns)
        if len(header) < needed or header != columns[:len(header)]:
            raise StorageInconsistentError(f"The {tab} tab header is not the expected one.")
        rows = []
        for number, raw in enumerate(values[1:], start=2):
            raw = [str(cell) for cell in raw] + [""] * (len(columns) - len(raw))
            if any(raw):
                rows.append((number, dict(zip(columns, raw[:len(columns)]))))
        return rows

    def todo(self):
        return self._table("ToDo", TODO_COLUMNS, TODO_REQUIRED)

    def cards(self):
        return {row["case_id"]: row for _, row in self._table("Index", INDEX_COLUMNS)}

    @staticmethod
    def _item(row, cards, as_of):
        opened = _parse_time(row["opened_at"])
        age = max(0, int((as_of - opened).total_seconds() // _DAY)) if opened else None
        reminder = None
        if age is not None and age >= NUDGE_DAYS:
            reminder = f"over {NUDGE_DAYS} days: offer to draft a nudge"
        elif age is not None and age >= FIRM_DAYS:
            reminder = f"over {FIRM_DAYS} days"
        card = cards.get(row["case"], {})
        return {"request_id": row["request_id"], "case": row["case"], "kind": row["kind"], "state": row["state"],
                "subject": row["subject"] or None, "counterpart": row["counterpart"] or "(no name)",
                "counterpart_address": row["counterpart_address"] or None, "snippet": row["snippet"] or None,
                "task": row["task"] or None,
                "opened_at": row["opened_at"], "age_days": age,
                "due_date": row["due_date"] or None, "reminder": reminder, "thread_link": row["thread_link"],
                "thread_id": row["thread_id"], "card_link": card.get("card_link") or None,
                "card_checked_through": card.get("mail_checked_through") or None,
                "updated_at": row["updated_at"]}

    def morning_list(self, as_of):
        cards = self.cards()
        owed, awaited, review, issues = [], [], [], []
        for number, row in self.todo():
            item = self._item(row, cards, as_of)
            if row["state"] in ("open", "review") and item["age_days"] is None:
                issues.append(f"ToDo row {number} has no readable opening time.")
            if row["state"] == "open" and row["kind"] == "reply_needed":
                owed.append(item)
            elif row["state"] == "open" and row["kind"] == "awaiting_reply":
                awaited.append(item)
            elif row["state"] == "review":
                review.append(item)
            elif row["state"] == "open":
                issues.append(f"ToDo row {number} has an unknown kind.")
        order = lambda item: (item["opened_at"], item["request_id"])
        return {"as_of": utc_stamp(as_of), "owed": sorted(owed, key=order), "awaited": sorted(awaited, key=order),
                "review": sorted(review, key=order), "issues": issues,
                "summary": {"owed": len(owed), "awaited": len(awaited), "review": len(review)}}

    def lookup(self, line, as_of):
        """Resolve a pasted notice or digest line to its ToDo rows and the case card."""
        request, thread = _REQUEST.search(line), _THREAD.search(line)
        if not request and not thread:
            raise SheetError("The line has no request ID or thread ID.")
        rows = [row for _, row in self.todo()
                if (request and row["request_id"] == request.group(1))
                or (not request and row["thread_id"] == thread.group(1))]
        if not rows:
            raise SheetError("No ToDo row matches the pasted line.")
        if len({row["case"] for row in rows}) != 1:
            raise SheetError("The pasted line matches rows in more than one case.")
        cards = self.cards()
        items = [self._item(row, cards, as_of) for row in rows]
        items.sort(key=lambda item: (item["state"] not in ("open", "review"), item["opened_at"], item["request_id"]))
        card = cards.get(rows[0]["case"], {})
        return {"case": rows[0]["case"], "thread_link": items[0]["thread_link"], "thread_id": items[0]["thread_id"],
                "card_link": card.get("card_link") or None, "card_checked_through": card.get("mail_checked_through") or None,
                "requests": items}

    def _find(self, request_id):
        found = [(n, row) for n, row in self.todo() if row["request_id"] == request_id]
        if len(found) != 1:
            raise SheetError(f"Request {request_id} needs exactly one ToDo row; found {len(found)}.")
        return found[0]

    def routing_fenced(self):
        rows = [row["value"] for _, row in self._table("Control", ("key", "value"))
                if row["key"] == "notification_writer"]
        if not rows:
            metadata = self.workspace.call(("sheets", "spreadsheets", "get"), {
                "spreadsheetId": self.sheet_id, "fields": "sheets(properties(title))"})
            sheets = metadata.get("sheets")
            if not isinstance(sheets, list) or not sheets:
                raise SheetError("The notification writer authority cannot be checked.")
            if any(sheet.get("properties", {}).get("title") in
                   {"RoutingPolicy", "RoutingAttempts", "RoutingProofs", "RoutingCommands", "RoutingHolds"} for sheet in sheets):
                raise SheetError("Notification enrollment exists but the writer fence is missing.")
            return False
        if rows != ["worker_v2"]:
            raise SheetError("The notification writer fence is unreadable.")
        return True

    def routing_status(self):
        if not self.routing_fenced():
            return {"mode": "legacy", "chat_controls_enabled": False}
        history = self._table("RoutingPolicy", ("revision", "activated_at", "cutoff", "audit", "policy"))
        if not history or any(r["revision"] != str(index) for index, (_, r) in enumerate(history, 1)):
            raise SheetError("Routing policy revision history is incomplete.")
        policy = json.loads(history[-1][1]["policy"])
        if not isinstance(policy, dict):
            raise SheetError("Routing policy is unreadable.")
        groups = policy.get("audiences")
        if not isinstance(groups, dict) or any(
                not isinstance(group, dict) or "selection" not in group
                or (group["selection"] is not None and not isinstance(group["selection"], dict))
                for group in groups.values()):
            raise SheetError("Routing audiences are unreadable.")
        controls = policy.get("reminders")
        if controls is not None and (not isinstance(controls, dict) or not isinstance(controls.get("cases"), dict)):
            raise SheetError("Reminder controls are unreadable.")
        registry = policy.get("connections", {})
        if not isinstance(registry, dict) or any(
                not isinstance(connections, dict) or any(
                    not isinstance(group, dict) or not isinstance(group.get("selection"), dict)
                    or group["selection"].get("connection") != alias
                    or group["selection"].get("channel") not in ("slack", "teams")
                    for alias, group in connections.items())
                for connections in registry.values()):
            raise SheetError("The approved route registry is unreadable.")
        control = dict((r["key"], r["value"]) for _, r in self._table("Control", ("key", "value")))
        return {"mode": "fenced", "revision": len(history), "chat_controls_enabled": controls is not None,
                "worker_enabled": control.get("enabled", "").lower() == "true",
                "reminders": controls if controls is not None else {"global": None, "cases": {}},
                "configured_routes": {key: (group.get("selection") or {}).get("channel", "off")
                                      for key, group in groups.items()},
                "registered_connections": {audience: {alias: group["selection"]["channel"]
                                                       for alias, group in connections.items()}
                                           for audience, connections in registry.items() if audience in groups}}

    def _available_chat_controls(self, expected_revision):
        status = self.routing_status()
        if not status["chat_controls_enabled"]:
            raise SheetError("Chat controls are not enabled by the worker.")
        if not status["worker_enabled"]:
            raise SheetError("The worker is disabled. It cannot apply reminder commands.")
        if status["revision"] != expected_revision:
            raise SheetError("Routing policy changed. Read the current status before submitting.")
        return status

    def set_reminder_pause(self, pause, case_id, expected_revision):
        if case_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", case_id):
            raise SheetError("An exact case ID is required for a case reminder control.")
        self._available_chat_controls(expected_revision)
        if case_id is not None and not any(row["case_id"] == case_id for _, row in self._table("Index", INDEX_COLUMNS)):
            raise SheetError("The case is not in the Secretary Index.")
        action = "pause_reminders" if pause else "resume_reminders"
        receipt = self._queue(action, case_id or "", str(expected_revision), {})
        return {"command_id": receipt["command_id"], "status": "queued",
                "scope": "case" if case_id else "global", "case_id": case_id,
                "requested": "paused" if pause else "resumed", "expected_revision": expected_revision}

    def select_route(self, audience, connection, expected_revision):
        status = self._available_chat_controls(expected_revision)
        if audience not in status["configured_routes"]:
            raise SheetError("The audience is not enrolled for chat selection.")
        if connection is not None and connection not in status["registered_connections"].get(audience, {}):
            raise SheetError("The connection is not in the approved route registry for this audience.")
        receipt = self._queue("select_route", audience, str(expected_revision), {"connection": connection})
        return {"command_id": receipt["command_id"], "status": "queued", "audience": audience,
                "connection": connection, "expected_revision": expected_revision}

    def reminder_command_status(self, command_id):
        return self._chat_command_status(command_id, {"pause_reminders", "resume_reminders"})

    def route_command_status(self, command_id):
        return self._chat_command_status(command_id, {"select_route"})

    def calendar_meeting_status(self, command_id):
        return self._chat_command_status(command_id, {"calendar_meeting"})

    def _chat_command_status(self, command_id, actions):
        if not re.fullmatch(r"[a-f0-9]{64}", command_id):
            raise SheetError("A valid command ID is required.")
        if not self.routing_fenced():
            raise SheetError("There is no enrolled command ledger.")
        headers = ("command_id", "action", "request_id", "expected", "payload", "state", "updated_at")
        matches = [r for _, r in self._table("RoutingCommands", headers) if r["command_id"] == command_id]
        if not matches:
            return {"command_id": command_id, "status": "not_found"}
        if any(r["action"] not in actions for r in matches) or len({
                tuple(r[k] for k in ("action", "request_id", "expected", "payload")) for r in matches}) != 1:
            raise SheetError("The command ID refers to conflicting or different requests.")
        terminal = [r for r in matches if r["state"] != "queued"]
        if len({r["state"] for r in terminal}) > 1:
            raise SheetError("The command has conflicting results.")
        result = terminal[-1] if terminal else matches[-1]
        receipt = {"command_id": command_id, "status": result["state"], "updated_at": result["updated_at"] or None}
        if result["action"] == "select_route":
            return {**receipt, "audience": result["request_id"], "connection": json.loads(result["payload"])["connection"]}
        if result["action"] == "calendar_meeting":
            return {**receipt, "request_id": result["request_id"], "ends_at": json.loads(result["payload"])["ends_at"]}
        return {**receipt, "case_id": result["request_id"] or None,
                "scope": "case" if result["request_id"] else "global", "requested": result["action"]}

    def _queue(self, action, request_id, expected, fields):
        payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        command = sha256(json.dumps([action, request_id, expected, payload],
                                    ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        self.workspace.call(("sheets", "spreadsheets", "values", "append"), {
            "spreadsheetId": self.sheet_id, "range": "RoutingCommands!A1", "valueInputOption": "RAW",
            "insertDataOption": "INSERT_ROWS"},
            {"values": [[command, action, request_id, expected, payload, "queued", ""]]})
        return {"request_id": request_id, "command_id": command, "status": "queued", "changed": False}

    def _write(self, cell, value):
        self.workspace.call(("sheets", "spreadsheets", "values", "update"), {
            "spreadsheetId": self.sheet_id, "range": f"ToDo!{cell}", "valueInputOption": "RAW"},
            {"values": [[value]]})

    def set_calendar_meeting(self, request_id, expected_updated_at, *, calendar_id=None, event_id=None, event=None):
        if not self.routing_fenced():
            raise SheetError("Calendar meeting links require enrolled notification routing.")
        if not re.fullmatch(r"[a-f0-9]{24}", request_id or ""):
            raise SheetError("Provide one exact ToDo request ID.")
        _, row = self._find(request_id)
        if row["state"] not in ("open", "review") or not expected_updated_at or row["updated_at"] != expected_updated_at:
            raise SheetError("The request must still be open or under review at the specified updated_at revision.")
        fields = {"event_key": None, "ends_at": None} if event is None else calendar_meeting_fields(calendar_id, event_id, event)
        return self._queue("calendar_meeting", request_id, expected_updated_at, fields)

    def set_task(self, request_id, task, due, now):
        """Write what to do and the due date for one open or review row.

        updated_at is written first, so a worker run that read the row before this write finds a
        conflict and leaves the row alone; the row is read back afterwards to confirm the result.
        """
        task = " ".join(str(task or "").split())
        if not task or len(task) > TASK_MAX:
            raise SheetError(f"The task must be 1 to {TASK_MAX} characters on one line.")
        if task[0] in "=+-@":
            raise SheetError("The task must not start with =, +, - or @.")
        due = due or ""
        if due and not _DUE.fullmatch(due):
            raise SheetError("The due date must be YYYY-MM-DD.")
        if len(TODO_COLUMNS) != 16:
            raise SheetError("The task column is not where this command expects it.")
        number, row = self._find(request_id)
        if row["state"] not in ("open", "review"):
            raise SheetError(f"Request {request_id} is {row['state']}; only open or review rows get a task.")
        if (row["task"], row["due_date"]) == (task, due):
            return {"request_id": request_id, "case": row["case"], "task": task, "due_date": due or None, "changed": False}
        if self.routing_fenced():
            return self._queue("set_task", request_id, row["updated_at"], {"task": task, "due_date": due})
        stamp = utc_stamp(now)
        for cell, value in ((f"L{number}", stamp), (f"P{number}", task), (f"J{number}", due)):
            self._write(cell, value)
        again_number, again = self._find(request_id)
        if (again_number, again["task"], again["due_date"], again["updated_at"]) != (number, task, due, stamp):
            raise SheetError(f"Request {request_id} changed while its task was written; run again.")
        return {"request_id": request_id, "case": row["case"], "task": task, "due_date": due or None, "changed": True}

    def close_from_card(self, request_id, evidence_id, now):
        """Close one open or review row because its case card shows every matching item closed.

        updated_at is written first, as in set_task, and the row is read back afterwards.
        """
        if not isinstance(evidence_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", evidence_id):
            raise SheetError("The closing evidence must be a message ID.")
        number, row = self._find(request_id)
        if row["state"] not in ("open", "review"):
            return {"request_id": request_id, "state": row["state"], "changed": False}
        if self.routing_fenced():
            return self._queue("close", request_id, row["updated_at"], {"evidence": evidence_id})
        stamp = utc_stamp(now)
        for cell, value in ((f"L{number}", stamp), (f"D{number}", "closed"), (f"K{number}", "card:" + evidence_id)):
            self._write(cell, value)
        again_number, again = self._find(request_id)
        if (again_number, again["state"], again["updated_at"]) != (number, "closed", stamp):
            raise SheetError(f"Request {request_id} changed while it was closed; run again.")
        return {"request_id": request_id, "state": "closed", "changed": True}

    def add_rows(self, rows):
        """Append new open ToDo rows (dicts by column) whose request IDs are not in the tab yet.

        Values are written raw, so nothing in them is read as a formula. The worker tracks the rows
        from then on: it fills subject, address and opening words, and closes them on a reply.
        """
        existing = {row["request_id"] for _, row in self.todo()}
        new = [row for row in rows if row["request_id"] not in existing]
        for row in new:
            if row["state"] != "open" or row["kind"] not in ("reply_needed", "awaiting_reply"):
                raise SheetError("Only open reply_needed or awaiting_reply rows can be added.")
            if any(isinstance(row.get(c), str) and row[c] and row[c][0] in "=+-@" for c in TODO_COLUMNS):
                raise SheetError("A ToDo value must not start with =, +, - or @.")
        if new and self.routing_fenced():
            for row in new:
                self._queue("add", row["request_id"], "", {c: row.get(c, "") for c in TODO_COLUMNS})
            return {"queued": len(new)}
        if new:
            self.workspace.call(("sheets", "spreadsheets", "values", "append"), {
                "spreadsheetId": self.sheet_id, "range": "ToDo!A1", "valueInputOption": "RAW",
                "insertDataOption": "INSERT_ROWS"}, {"values": [[row.get(c, "") for c in TODO_COLUMNS] for row in new]})
            saved = {row["request_id"] for _, row in self.todo()}
            missing = [row["request_id"] for row in new if row["request_id"] not in saved]
            if missing:
                raise SheetError(f"{len(missing)} new ToDo row(s) did not read back.")
        return [row["request_id"] for row in new]

    def mark_no_reply_needed(self, request_id, now, expected_updated_at=None):
        def find():
            return self._find(request_id)

        number, row = find()
        if row["state"] not in ("open", "review"):
            raise SheetError(f"Request {request_id} is {row['state']}; only open or review rows can be changed.")
        if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
            raise SheetError(f"Request {request_id} changed since it was shown; read it again.")
        again_number, again = find()  # the worker may have written in between
        if (again_number, again) != (number, row):
            raise SheetError(f"Request {request_id} changed while it was being marked; read it again.")
        if self.routing_fenced():
            return self._queue("suppress", request_id, row["updated_at"], {})
        stamp = utc_stamp(now)
        for column, value in (("D", NO_REPLY_NEEDED), ("L", stamp)):
            self.workspace.call(("sheets", "spreadsheets", "values", "update"), {
                "spreadsheetId": self.sheet_id, "range": f"ToDo!{column}{number}", "valueInputOption": "RAW"},
                {"values": [[value]]})
        return {"request_id": request_id, "case": row["case"], "previous_state": row["state"],
                "state": NO_REPLY_NEEDED, "updated_at": stamp}


def _text(report):
    lines = [f"Morning list, as of {report['as_of']}"]
    for title, key in (("Replies you owe, oldest first", "owed"), ("Replies you are waiting for, oldest first", "awaited"),
                       ("Needs review", "review")):
        lines.append(f"{title} ({len(report[key])})")
        for item in report[key] or [None]:
            if item is None:
                lines.append("- none")
                continue
            age = "age unknown" if item["age_days"] is None else f"{item['age_days']} day(s)"
            extra = "".join(f" · {part}" for part in (item["due_date"] and f"due {item['due_date']}", item["reminder"]) if part)
            subject = item["subject"] or "(subject not recorded)"
            lines.append(f"- [{item['case']}] {subject} — {item['counterpart']} · {age}{extra} · request {item['request_id']}")
            if item["task"]:
                lines.append(f"  To do: {item['task']}")
            lines.append(f"  {item['thread_link']}")
    lines += [f"Issue: {issue}" for issue in report["issues"]]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--docs-config", required=True, help="private JSON with sheet_id and gws_config_dir")
    parser.add_argument("--as-of", help="ISO time; defaults to now")
    commands = parser.add_subparsers(dest="command", required=True)
    morning = commands.add_parser("morning", help="replies owed and awaited, oldest first, and review items")
    morning.add_argument("--format", choices=("json", "text"), default="json")
    lookup = commands.add_parser("lookup", help="resolve a pasted Slack notice or digest line")
    lookup.add_argument("--line", required=True)
    mark = commands.add_parser("no-reply-needed", help="stop reminders for one request, on the owner's request")
    mark.add_argument("--request-id", required=True)
    mark.add_argument("--expected-updated-at", help="the updated_at value the owner saw")
    task = commands.add_parser("set-task", help="write what to do and the due date for one open request")
    task.add_argument("--request-id", required=True)
    task.add_argument("--task", required=True, help="one short line, in the owner's language")
    task.add_argument("--due", help="YYYY-MM-DD, if the mail gives a deadline")
    meeting = commands.add_parser("set-calendar-meeting", help="link a verified Calendar event or clear its digest cutoff")
    meeting.add_argument("--request-id", required=True)
    meeting.add_argument("--expected-updated-at", required=True, help="the ToDo revision checked by the operator")
    meeting.add_argument("--calendar-id", help="exact calendar ID used when reading the event")
    meeting.add_argument("--event-id", help="exact Google Calendar event ID")
    source = meeting.add_mutually_exclusive_group(required=True)
    source.add_argument("--event-json", help="private JSON containing the verified Google Calendar event")
    source.add_argument("--clear", action="store_true", help="remove the cutoff after a cancellation or unlink")
    meeting_poll = commands.add_parser("calendar-meeting-status", help="read a submitted Calendar linkage receipt")
    meeting_poll.add_argument("--command-id", required=True)
    commands.add_parser("routing-status", help="show configured routes and worker-applied pause state")
    for command in ("pause-reminders", "resume-reminders"):
        control = commands.add_parser(command, help="submit an owner-authorized reminder control")
        scope = control.add_mutually_exclusive_group(required=True)
        scope.add_argument("--all", action="store_true", help="one global reminder gate")
        scope.add_argument("--case-id", help="one exact case registry ID")
        control.add_argument("--expected-revision", type=int, required=True)
    poll = commands.add_parser("reminder-command-status", help="read the worker's receipt for a submitted control")
    poll.add_argument("--command-id", required=True)
    select = commands.add_parser("select-route", help="select one previously approved connection or Off")
    select.add_argument("--audience", required=True)
    select.add_argument("--expected-revision", type=int, required=True)
    destination = select.add_mutually_exclusive_group(required=True)
    destination.add_argument("--connection", help="a registered connection alias for the audience")
    destination.add_argument("--off", action="store_true")
    route_poll = commands.add_parser("route-command-status", help="read the worker's receipt for a route selection")
    route_poll.add_argument("--command-id", required=True)
    args = parser.parse_args(argv)
    try:
        with open(args.docs_config, encoding="utf-8") as stream:
            config = json.loads(stream.read(4097))
        sheet = SecretarySheet(GWSWorkspace(config["gws_config_dir"]), config["sheet_id"])
        as_of = _parse_time(args.as_of) if args.as_of else datetime.now(timezone.utc)
        if as_of is None:
            raise SheetError("--as-of needs an ISO time with a timezone.")
        if args.command == "morning":
            report = sheet.morning_list(as_of)
            print(_text(report) if args.format == "text" else json.dumps(report, indent=2, ensure_ascii=False))
        elif args.command == "lookup":
            print(json.dumps(sheet.lookup(args.line, as_of), indent=2, ensure_ascii=False))
        elif args.command == "set-task":
            print(json.dumps(sheet.set_task(args.request_id, args.task, args.due, datetime.now(timezone.utc)),
                             indent=2, ensure_ascii=False))
        elif args.command == "set-calendar-meeting":
            event = None
            if args.event_json:
                with open(args.event_json, encoding="utf-8") as stream:
                    event = json.loads(stream.read(65537))
                if not isinstance(event, dict):
                    raise SheetError("The event file must contain a Google Calendar event object.")
            elif args.calendar_id or args.event_id:
                raise SheetError("--clear takes only the ToDo request ID and revision.")
            print(json.dumps(sheet.set_calendar_meeting(args.request_id, args.expected_updated_at,
                                                       calendar_id=args.calendar_id, event_id=args.event_id, event=event), indent=2))
        elif args.command == "calendar-meeting-status":
            print(json.dumps(sheet.calendar_meeting_status(args.command_id), indent=2))
        elif args.command == "routing-status":
            print(json.dumps(sheet.routing_status(), indent=2))
        elif args.command in ("pause-reminders", "resume-reminders"):
            print(json.dumps(sheet.set_reminder_pause(args.command == "pause-reminders",
                                                      args.case_id, args.expected_revision), indent=2))
        elif args.command == "reminder-command-status":
            print(json.dumps(sheet.reminder_command_status(args.command_id), indent=2))
        elif args.command == "select-route":
            print(json.dumps(sheet.select_route(args.audience, args.connection, args.expected_revision), indent=2))
        elif args.command == "route-command-status":
            print(json.dumps(sheet.route_command_status(args.command_id), indent=2))
        else:
            print(json.dumps(sheet.mark_no_reply_needed(args.request_id, datetime.now(timezone.utc), args.expected_updated_at), indent=2))
    except (SheetError, StorageInconsistentError, WorkspaceError, OSError, KeyError, ValueError) as error:
        print(f"Secretary sheet: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
