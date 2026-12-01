"""Draft an enrolled recruiting reply after the worker records Slack delivery."""

import argparse
from hashlib import sha256
import json
import re
import subprocess
import sys
import time
from datetime import date, datetime, time as clock, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .localization import JA_TRANSLATIONS
from .drive_memory import GWSWorkspace, StorageInconsistentError, WorkspaceError
from .mail_reader import RUNNERS, BriefConfig, BriefConfigError, MailUnavailable, timestamp
from .pasted_draft import draft_from_line, draft_recipients
from .secretary_sheet import SecretarySheet, SheetError

NOTIFICATION_COLUMNS = (
    "delivery_key", "destination", "channel", "event_id", "event_type", "request_id",
    "content_version", "state", "attempts", "http_status", "updated_at",
)
PACIFIC = ZoneInfo("America/Los_Angeles")
HOUR = timedelta(hours=1)


class CalendarAvailability(GWSWorkspace):
    """Allow only the Calendar free/busy endpoint in the calendar profile."""

    allowed_methods = frozenset({("calendar", "freebusy", "query")})


def candidate_slots(calendar, interviewer, days, start_time=clock(10), end_time=clock(17),
                    duration=HOUR, *, step=HOUR, allow_same_day=False, now=None):
    first = datetime.combine(days[0], start_time, PACIFIC)
    last = datetime.combine(days[-1], end_time, PACIFIC)
    ids = ("primary", interviewer)
    data = calendar.call(("calendar", "freebusy", "query"), {}, {
        "timeMin": first.isoformat(),
        "timeMax": last.isoformat(),
        "timeZone": PACIFIC.key,
        "items": [{"id": key} for key in ids],
    })
    busy = []
    if data.get("groups") or set(data["calendars"]) != set(ids):
        raise ValueError("Calendar API did not identify exactly the two enrolled calendars.")
    for key in ids:
        result = data["calendars"][key]
        if result.get("errors") or not isinstance(result.get("busy"), list):
            raise ValueError("Calendar availability is incomplete.")
        for interval in result["busy"]:
            start, end = (timestamp(interval[k]) for k in ("start", "end"))
            if start >= end:
                raise ValueError("Calendar API returned an invalid busy interval.")
            busy.append((start, end))
    slots = []
    additional = []
    for day in days:
        start = datetime.combine(day, start_time, PACIFIC)
        end = datetime.combine(day, end_time, PACIFIC)
        first_slot = True
        while start + duration <= end:
            if (now is None or start > now) and all(
                    start + duration <= left or start >= right for left, right in busy):
                (slots if first_slot else additional).append(start)
                first_slot = False
                if not allow_same_day:
                    break
                start += duration
            else:
                start += step
        if len(slots) == 3:
            return slots
    if allow_same_day and len(slots) + len(additional) >= 3:
        return sorted((slots + additional)[:3])
    raise ValueError("Fewer than three eligible interview slots were found.")


def reply_body(slots, template, duration=HOUR, *, locale="ja"):
    if locale == "en":
        pattern = "- {start:%a, %b} {day}, {start.year}, {start:%H:%M}–{end:%H:%M} PT"
    else:
        pattern = JA_TRANSLATIONS["slot_template"]
    lines = "\n".join(
        pattern.format(start=start, day=start.day, end=start + duration,
                       weekday=JA_TRANSLATIONS["weekdays"][start.weekday()])
        for start in slots
    )
    if template.count("{slots}") != 1:
        raise ValueError("The approved reply template must contain one {slots} placeholder.")
    return template.replace("{slots}", lines)


def enrolled_request(sheet, plan):
    if "request_id" in plan and "thread_id" in plan:
        return plan["request_id"], plan["thread_id"]
    minimum = timestamp(plan["not_before"])
    if not plan["subject"] or not plan["counterpart"]:
        raise ValueError("Automatic enrollment needs an exact subject, sender and start time.")
    matches = []
    for _, row in sheet.todo():
        if (row["case"] == "recruiting" and row["kind"] == "reply_needed"
                and row["subject"] == plan["subject"]
                and row["counterpart_address"].casefold() == plan["counterpart"].casefold()
                and timestamp(row["opened_at"]) >= minimum):
            matches.append(row)
    if len(matches) > 1:
        raise SheetError("More than one recruiting request matches the automatic enrollment.")
    if not matches or matches[0]["state"] != "open":
        return None
    return matches[0]["request_id"], matches[0]["thread_id"]


def run(sheet, mailbox, recipients, calendar, plan, now):
    if sheet.routing_fenced():
        return {"status": "routing_held"}
    enrollment = enrolled_request(sheet, plan)
    if enrollment is None:
        return {"status": "waiting_for_slack"}
    request, thread = enrollment
    interviewer = plan["interviewer_calendar"]
    days = sorted({date.fromisoformat(value) for value in plan["candidate_dates"]})
    today = now.astimezone(PACIFIC).date()
    if (not re.fullmatch(r"[a-f0-9]{24}", request)
            or not re.fullmatch(r"[a-f0-9]{6,32}", thread)
            or not re.fullmatch(r"[^@\s]+@[^@\s]+", interviewer)
            or interviewer.casefold() in mailbox.identities
            or not 3 <= len(days) <= 5 or (days[-1] - days[0]).days > 6
            or any(day < today or day.weekday() >= 5 for day in days)):
        raise ValueError("Invalid recruiting enrollment or candidate dates.")
    receipts = sheet._table("Notifications", NOTIFICATION_COLUMNS)
    accepted = any(
        row["request_id"] == request and row["event_id"] == f"notice:{request}"
        and row["destination"] == plan["slack_destination"]
        and row["channel"] == "slack" and row["event_type"] == "action_needed"
        and row["state"] == "accepted"
        for _, row in receipts
    )
    if not accepted:
        return {"status": "waiting_for_slack"}
    slots = candidate_slots(calendar, interviewer, days)
    result = draft_from_line(
        sheet, mailbox, recipients, f"request {request}", now, body=reply_body(slots, plan["reply_template"]),
        expected_request=(request, thread),
    )
    return {"slots": [slot.isoformat() for slot in slots], **result["gmail_draft"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("config", "docs-config", "plan", "calendar-profile"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--runner", choices=RUNNERS, default="claude")
    parser.add_argument("--completion-file", type=Path, help="skip an already completed plan on scheduled runs")
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args(argv)
    if not 0 <= args.wait_seconds <= 3600:
        parser.error("--wait-seconds must be between 0 and 3600")
    try:
        mailbox = BriefConfig.load(args.config, args.runner)
        recipients = draft_recipients(args.config)
        docs = json.loads(args.docs_config.read_text(encoding="utf-8"))
        raw_plan = args.plan.read_bytes()
        revision = sha256(raw_plan).hexdigest()
        if (args.completion_file and args.completion_file.exists()
                and args.completion_file.read_text(encoding="utf-8").strip() == revision):
            return 0
        plan = json.loads(raw_plan)
        sheet = SecretarySheet(GWSWorkspace(docs["gws_config_dir"]), docs["sheet_id"])
        calendar = CalendarAvailability(args.calendar_profile)
        if plan.get("mode") == "inbox":
            from .recruiting_inbox import process_inbox
            return process_inbox(sheet, mailbox, recipients, calendar, plan,
                                 datetime.now(timezone.utc), args.completion_file)
        deadline = time.monotonic() + args.wait_seconds
        while True:
            result = run(sheet, mailbox, recipients, calendar, plan, datetime.now(timezone.utc))
            remaining = deadline - time.monotonic()
            if result["status"] != "waiting_for_slack" or remaining <= 0:
                break
            time.sleep(min(15, remaining))
    except (BriefConfigError, MailUnavailable, SheetError, StorageInconsistentError,
            WorkspaceError, OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"Recruiting draft held: {error}", file=sys.stderr)
        return 2
    if args.completion_file and result["status"] in {"saved", "reused", "existing_draft"}:
        pending = args.completion_file.with_suffix(".tmp")
        with pending.open("w", encoding="utf-8") as handle:
            handle.write(revision + "\n")
        pending.replace(args.completion_file)
    if result["status"] != "waiting_for_slack" or not args.completion_file:
        print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"saved", "reused", "waiting_for_slack"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
