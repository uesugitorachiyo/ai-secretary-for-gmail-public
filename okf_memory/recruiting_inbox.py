"""Resolve new Slack-delivered recruiting requests and draft from explicit mail constraints."""

import sys
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from hashlib import sha256
from datetime import date, datetime, time, timedelta, timezone
from email.utils import getaddresses
from pathlib import Path

from .localization import JA_TRANSLATIONS
from .mail_reader import GmailReader, _decode, _parts, timestamp
from .pasted_draft import draft_from_line
from .recruiting_draft import NOTIFICATION_COLUMNS, PACIFIC, candidate_slots, reply_body
from .secretary_sheet import SheetError, utc_stamp

DATE = JA_TRANSLATIONS["explicit_date"]
HOURS = r"[0-9]{1,2}:[0-9]{2}"
WEEKDAYS = JA_TRANSLATIONS["weekdays"]
request_pattern = JA_TRANSLATIONS["explicit_request"].replace("{DATE}", DATE).replace("{HOURS}", HOURS)
REQUEST = re.compile(request_pattern)
TEMPLATE = JA_TRANSLATIONS["recruiting_reply"]
CLARIFICATION_START = r"^\s*(?:To clarify:|" + re.escape(JA_TRANSLATIONS["clarification_marker"]) + r")\s*"


class HoldForReview(ValueError):
    """The request has no unambiguous supported scheduling interpretation."""


ENGLISH_DAYS = "Monday Tuesday Wednesday Thursday Friday".split()
ENGLISH_DAY = "|".join(ENGLISH_DAYS)
ENGLISH_REQUEST = re.compile(
    r"(?:(?:Hi|Hello)[,.]?\s+)?(?:Could you|Can you|Would you|Please) (?:please )?"
    r"(?:suggest|send|share|propose) (?:three|3) "
    r"(?P<duration>one-hour|1-hour|30-minute|45-minute|60-minute|90-minute) "
    r"(?:interview slots|interview times|times) (?:for both interviewers|when both interviewers are available) "
    rf"(?P<week_prefix>next week )?(?:on )?(?:either )?"
    rf"(?P<days>(?:{ENGLISH_DAY}) (?:or|and) (?:{ENGLISH_DAY})) "
    r"afternoons?(?P<week_suffix> next week)?(?: \(Pacific Time\)| Pacific Time)?[.?]?"
    r"(?:\s+(?:Thanks|Thank you)[.!]?)?",
    re.IGNORECASE,
)
JAPANESE_RELATIVE = re.compile(JA_TRANSLATIONS["relative_request"])
ENGLISH_TEMPLATE = (
    "Thank you for reaching out about the interview. Both interviewers are available at the following times "
    "(Pacific Time):\n\n{slots}\n\nPlease let us know which option works best.\n"
)


def relative_conditions(body, received_at, languages):
    normalized = " ".join(unicodedata.normalize("NFKC", body).split())
    for locale, pattern in (("en", ENGLISH_REQUEST), ("ja", JAPANESE_RELATIVE)):
        if locale not in languages or not (match := pattern.fullmatch(normalized)):
            continue
        local_day = received_at.astimezone(PACIFIC).date()
        next_monday = local_day + timedelta(days=7 - local_day.weekday())
        if locale == "en":
            if bool(match["week_prefix"]) == bool(match["week_suffix"]):
                raise HoldForReview("The candidate week is missing or repeated.")
            days = [index for index, name in enumerate(ENGLISH_DAYS) if name.lower() in match["days"].lower()]
        else:
            days = [WEEKDAYS.index(name) for name in set(match["days"]) & set(WEEKDAYS[:5])]
        unique_days = sorted(set(days))
        if len(unique_days) != 2:
            raise HoldForReview("The request must identify two distinct candidate weekdays.")
        minutes = re.match(r"[0-9]+", match["duration"])
        duration = (60 if match["duration"].lower() in {JA_TRANSLATIONS["one_hour"], "one-hour", "1-hour"}
                    else int(minutes.group()))
        return [next_monday + timedelta(days=day) for day in unique_days], timedelta(minutes=duration), locale
    return None


def parse_conditions(body, now):
    match = REQUEST.fullmatch(unicodedata.normalize("NFKC", body).strip())
    if not match:
        raise HoldForReview("The email does not state one supported, explicit scheduling request.")

    def day(key):
        value = match[key]
        numbers = [int(number) for number in re.findall(r"[0-9]+", value)]
        return date(*numbers)

    def hour(key):
        return time(*(int(number) for number in match[key].split(":")))

    try:
        first, last = day("first"), day("last")
        start, end = hour("start"), hour("end")
    except ValueError:
        raise HoldForReview("The email contains an invalid date or time.") from None
    local_now = now.astimezone(PACIFIC)
    if first <= local_now.date() or not 0 <= (last - first).days <= 30 or start >= end:
        raise HoldForReview("The proposed date or time window is outside the supported range.")
    excluded = set(match["excluded"] or "") & set(WEEKDAYS)
    days = [
        current for offset in range((last - first).days + 1)
        if (current := first + timedelta(days=offset)).weekday() < 5
        and WEEKDAYS[current.weekday()] not in excluded
    ]
    if len(days) < 3:
        raise HoldForReview("Fewer than three distinct candidate weekdays were specified.")
    duration = timedelta(minutes=60 if match["duration"] == JA_TRANSLATIONS["one_hour"] else int(match["duration"][:-1]))
    return days, start, end, duration


def addresses(headers, name):
    values = [item["value"] for item in headers if item["name"].casefold() == name]
    return [address.casefold() for _, address in getaddresses(values)]


def read_request(mailbox, request, report, preview):
    if preview["status"] == "needs_review" or len(report["ours"]) != 1:
        raise HoldForReview("The thread does not have exactly one verified reply obligation.")
    sources = report["ours"][0]["sources"]
    message_id = request["last_evidence_id"] or request["opening_message_id"]
    if not sources or max(sources, key=lambda item: timestamp(item["date"]))["id"] != message_id:
        raise HoldForReview("The latest scheduling evidence could not be verified.")
    return read_message(mailbox, request, message_id)


def read_message(mailbox, request, message_id):
    if not re.fullmatch(r"[a-f0-9]{6,32}", message_id):
        raise HoldForReview("The original Gmail message could not be identified.")
    reader = GmailReader(mailbox)
    identity = reader._get(["getProfile"])["emailAddress"].casefold()
    if identity != mailbox.account:
        raise HoldForReview("The Gmail read profile does not match the secretary mailbox.")
    message = reader._get(["messages", "get"], id=message_id, format="full")
    payload = message["payload"]
    headers = payload["headers"]
    sender = request["counterpart_address"].casefold()
    if (message["id"] != message_id or message["threadId"] != request["thread_id"]
            or set(message["labelIds"]) & {"SENT", "DRAFT", "SPAM", "TRASH"}
            or addresses(headers, "from") != [sender]
            or addresses(headers, "to") != [mailbox.account]
            or addresses(headers, "reply-to") not in ([], [sender])
            or addresses(headers, "cc") or addresses(headers, "bcc")):
        raise HoldForReview("The source is outside the approved one-to-one mail scope.")
    parts = [part for part in _parts(payload) if part.get("mimeType") == "text/plain" and not part.get("filename")]
    if len(parts) != 1 or not parts[0].get("body", {}).get("data"):
        raise HoldForReview("The email does not contain one readable plain-text request.")
    try:
        body = _decode(parts[0]["body"]["data"]).decode("utf-8")
    except UnicodeDecodeError:
        raise HoldForReview("The message encoding could not be verified.") from None
    try:
        received_at = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc)
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        raise HoldForReview("The Gmail receipt time could not be verified.") from None
    return body, received_at


def clarification_body(body):
    # Gmail's plain-text reply uses a quoted tail. Only remove it when the entire tail is quoted.
    before, separator, tail = body.replace("\r\n", "\n").partition("\nOn ")
    if separator and re.fullmatch(r"[^\n]*(?:[ \t]+|\n[ \t]*)wrote:[ \t]*\n"
                               r"(?:[ \t]*>[^\n]*(?:\n|$)|[ \t]*\n)+", tail):
        body = before
    else:
        lines = body.strip().splitlines()
        first_quote = next((i for i, line in enumerate(lines) if line.lstrip().startswith(">")), None)
        if first_quote is not None and all(not line.strip() or line.lstrip().startswith(">") for line in lines[first_quote:]):
            body = "\n".join(lines[:first_quote])
    return re.sub(CLARIFICATION_START, "", body, flags=re.IGNORECASE)


def merge_clarification(original, update):
    """Combine the supported missing-field replies with their original narrow request."""
    original, update = (" ".join(unicodedata.normalize("NFKC", x).split()) for x in (original, update))
    if re.fullmatch(r"(?:Please|Could you) (?:suggest|send|share|propose) (?:three|3) interview slots for both interviewers next week[.?]?", original, re.I):
        match = re.fullmatch(
            rf"(?:Either )?(?P<days>(?:{ENGLISH_DAY}) or (?:{ENGLISH_DAY})) afternoons?[,;.]? "
            r"(?:for )?(?P<duration>one hour|1 hour|30 minutes|45 minutes|60 minutes|90 minutes)[.]?",
            update, re.I,
        )
        if match:
            duration = match["duration"].lower().replace(" ", "-").removesuffix("s")
            return f"Please suggest three {duration} interview slots for both interviewers next week on {match['days']} afternoon."
    match = re.fullmatch(JA_TRANSLATIONS["clarification_merge_original"], original)
    if match:
        duration = re.fullmatch(JA_TRANSLATIONS["clarification_merge_duration"], update)
        if duration:
            return JA_TRANSLATIONS["clarification_merge_template"].format(days=match[1], duration=duration[1])
    return update


def missing_conditions(body):
    """Summarize missing constraints with fixed codes, without copying email text."""
    normalized = unicodedata.normalize("NFKC", body).casefold()
    japanese = bool(re.search(JA_TRANSLATIONS["language_detection"], normalized))
    if japanese:
        checks = JA_TRANSLATIONS["condition_patterns"]
    else:
        checks = {
            "dates": r"\b(?:next week|this week|[0-9]{4}-[0-9]{2}-[0-9]{2})\b",
            "weekdays": rf"\b(?:{ENGLISH_DAY}|weekdays?)\b",
            "hours": r"\b(?:morning|afternoons?|[0-9]{1,2}:[0-9]{2})\b",
            "duration": r"\b(?:one|[0-9]+)[ -](?:hours?|minutes?)\b",
        }
    missing = [key for key, pattern in checks.items() if not re.search(pattern, normalized, re.IGNORECASE)]
    return ("ja" if japanese else "en") + ":" + ",".join(missing or ["confirm"])


def remaining_conditions(previous, update):
    """Remove only conditions supplied by a supported, unambiguous partial reply."""
    locale, _, reasons = previous.partition(":")
    normalized = " ".join(unicodedata.normalize("NFKC", update).split())
    if locale == "en":
        partial = re.fullmatch(
            rf"(?:(?P<weekdays>(?:{ENGLISH_DAY}) or (?:{ENGLISH_DAY}))"
            r"(?: (?P<hours>afternoons?))?|(?P<only_hours>afternoons?)|"
            r"(?P<duration>(?:one|1) hour|(?:30|45|60|90) minutes))[.]?",
            normalized, re.IGNORECASE,
        )
    elif locale == "ja":
        partial = re.fullmatch(JA_TRANSLATIONS["partial_conditions"], normalized)
    else:
        return previous
    if not partial:
        return previous
    supplied = {field for field in ("weekdays", "hours", "duration") if partial[field]}
    if partial["weekdays"]:
        weekdays = re.split(JA_TRANSLATIONS["split_weekdays"], partial["weekdays"].casefold())
        if weekdays[0].rstrip(JA_TRANSLATIONS["weekday_suffix"]) == weekdays[1].rstrip(JA_TRANSLATIONS["weekday_suffix"]):
            supplied.discard("weekdays")
    if partial["only_hours"]:
        supplied.add("hours")
    remaining = [field for field in reasons.split(",") if field not in supplied]
    return f"{locale}:{','.join(remaining or ['confirm'])}"


def queue_schedule_notice(sheet, request, destination, kind, code, now):
    name = {"scheduling_hold": "schedule-hold", "scheduling_ready": "schedule-ready",
            "scheduling_remaining": "schedule-remaining"}[kind]
    event_id = f"{name}:{request}"
    identity = f"{destination}:{event_id}"
    if kind == "scheduling_remaining":
        identity += f":{code}"
    key = "hold-queue:" + sha256(identity.encode()).hexdigest()[:24]
    if any(row["delivery_key"] == key for _, row in sheet._table("Notifications", NOTIFICATION_COLUMNS)):
        return
    values = [key, destination, "slack", event_id, kind, request,
              code, "queued", "0", "", utc_stamp(now)]
    sheet.workspace.call(("sheets", "spreadsheets", "values", "append"), {
        "spreadsheetId": sheet.sheet_id, "range": "Notifications!A:K",
        "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS",
    }, {"values": [values]})


def latest_explicit_clarification(mailbox, request):
    """Find a marked clarification when the worker kept the original evidence pointer."""
    reader = GmailReader(mailbox)
    if reader._get(["getProfile"])["emailAddress"].casefold() != mailbox.account:
        return None
    thread = reader._get(["threads", "get"], id=request["thread_id"], format="minimal")
    messages = [item for item in thread.get("messages", []) if "DRAFT" not in item.get("labelIds", [])]
    if thread.get("id") != request["thread_id"] or len(messages) != 2:
        return None
    first, latest = sorted(messages, key=lambda item: int(item["internalDate"]))
    if first["id"] != request["opening_message_id"] or first["internalDate"] == latest["internalDate"]:
        return None
    try:
        body, _ = read_message(mailbox, request, latest["id"])
    except HoldForReview:
        return None
    if not re.match(CLARIFICATION_START, body, re.IGNORECASE):
        return None
    return latest["id"]


def process_inbox(sheet, mailbox, recipients, calendar, plan, now, completion_file):
    if sheet.routing_fenced():
        print("Recruiting inbox held. The active notification mode has no recruiting authority.", file=sys.stderr)
        return 3
    approved = set(recipients["recruiting"]["to"])
    approved = {address for address in approved if not address.startswith("@")}
    interviewer = plan["interviewer_calendar"]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", interviewer) or interviewer.casefold() in mailbox.identities:
        raise ValueError("The second calendar needs one approved mailbox address.")
    cutoff = timestamp(plan["not_before"])
    languages = plan.get("languages", ["en", "ja"])
    if not isinstance(languages, list) or not languages or any(lang not in {"en", "ja"} for lang in languages):
        raise ValueError("Set the accepted recruiting languages to en, ja, or both.")
    notifications = sheet._table("Notifications", NOTIFICATION_COLUMNS)
    receipts = {
        row["request_id"] for _, row in notifications
        if row["channel"] == "slack" and row["destination"] == plan["slack_destination"]
        and row["event_type"] == "action_needed" and row["state"] == "accepted"
        and row["event_id"] == f'notice:{row["request_id"]}'
    }
    delivered_holds = {
        row["request_id"] for _, row in notifications
        if row["channel"] == "slack" and row["destination"] == plan["slack_destination"]
        and row["state"] == "accepted" and row["event_id"] == f'schedule-hold:{row["request_id"]}'
    }
    hold_codes = {
        row["request_id"]: row["content_version"] for _, row in notifications
        if row["destination"] == plan["slack_destination"] and row["channel"] == "slack"
        and row["state"] == "queued" and row["event_type"] in {"scheduling_hold", "scheduling_remaining"}
        and re.fullmatch(r"(?:en|ja):(?:dates|weekdays|hours|duration|confirm)(?:,(?:dates|weekdays|hours|duration|confirm))*",
                         row["content_version"])
    }
    rows = [row for _, row in sheet.todo()]
    counts = Counter(row["request_id"] for row in rows)
    eligible = [
        row for row in rows if row["request_id"] in receipts and counts[row["request_id"]] == 1
        and row["case"] == "recruiting" and row["state"] == "open" and row["kind"] == "reply_needed"
        and row["counterpart_address"].casefold() in approved and timestamp(row["opened_at"]) >= cutoff
    ]
    # Gmail's per-thread lock and readback are the write authority. This journal only avoids repeating finished work.
    journal = sqlite3.connect(str(Path(completion_file).with_suffix(".sqlite3")) if completion_file else ":memory:")
    try:
        journal.execute("CREATE TABLE IF NOT EXISTS finished (request TEXT PRIMARY KEY, status TEXT NOT NULL)")
        journal.execute("CREATE TABLE IF NOT EXISTS held_evidence (request TEXT PRIMARY KEY, message TEXT NOT NULL)")
        for row in eligible:
            request, thread = row["request_id"], row["thread_id"]
            if not re.fullmatch(r"[a-f0-9]{24}", request) or not re.fullmatch(r"[a-f0-9]{6,32}", thread):
                continue
            previous = journal.execute("SELECT status FROM finished WHERE request=?", (request,)).fetchone()
            evidence = row["last_evidence_id"] or row["opening_message_id"]
            recovering = previous is not None and previous[0] == "held_for_review"
            if previous and not recovering:
                continue
            if recovering:
                if sum(other["thread_id"] == thread and other["kind"] == "reply_needed"
                       and other["state"] in {"open", "review"} for other in rows) != 1:
                    continue
                if request in delivered_holds and evidence == row["opening_message_id"]:
                    fallback = latest_explicit_clarification(mailbox, row)
                    if fallback:
                        evidence = fallback
                        row = {**row, "last_evidence_id": fallback}
                checkpoint = journal.execute("SELECT message FROM held_evidence WHERE request=?", (request,)).fetchone()
                if ("v1:" + evidence) == (checkpoint[0] if checkpoint else "v1:" + row["opening_message_id"]):
                    continue
            slots = []
            hold_code = None
            ready_locale = None

            def make_body(report, preview):
                nonlocal hold_code, ready_locale
                body, received_at = read_request(mailbox, row, report, preview)
                if recovering:
                    original, original_received = read_message(mailbox, row, row["opening_message_id"])
                    update = clarification_body(body)
                    body = merge_clarification(original, update)
                    if body != update:
                        received_at = original_received
                try:
                    relative = relative_conditions(body, received_at, languages)
                    if relative:
                        days, duration, locale = relative
                        start, end = time(12), time(17)
                    elif "ja" in languages:
                        days, start, end, duration = parse_conditions(body, now)
                        locale = "ja"
                    else:
                        raise HoldForReview("The scheduling conditions are outside the supported language or phrasing.")
                except HoldForReview:
                    if recovering:
                        previous_code = hold_codes.get(request, missing_conditions(original))
                        hold_code = remaining_conditions(previous_code, update)
                    else:
                        hold_code = missing_conditions(body)
                    raise
                try:
                    slots.extend(candidate_slots(
                        calendar, interviewer, days, start, end, duration, step=timedelta(minutes=30),
                        allow_same_day=relative is not None, now=now,
                    ))
                except ValueError:
                    raise HoldForReview("The two calendars could not establish three valid slots.") from None
                ready_locale = locale
                template = ENGLISH_TEMPLATE if locale == "en" else TEMPLATE
                return reply_body(slots, template, duration, locale=locale)

            def build_recovery(config, *_):
                _, received = read_message(mailbox, row, evidence)
                if received > now:
                    raise HoldForReview("The clarification arrived after this run's cutoff.")
                return {"coverage": "complete", "review": [], "verified_through": now.isoformat(),
                        "corrections": [], "theirs": [], "ours": [{
                            "id": request, "case": "recruiting", "action": "Reply with interview availability",
                            "sources": [{"id": evidence, "date": received.isoformat(), "verification": "verified"}],
                        }]}

            try:
                result = draft_from_line(
                    sheet, mailbox, recipients, f"request {request}", now,
                    expected_request=(request, thread), body_from_report=make_body,
                    **({"build": build_recovery} if recovering else {}),
                )["gmail_draft"]
            except (HoldForReview, SheetError) as error:
                result = {"status": "held_for_review", "reason": str(error)}
            status = result["status"]
            if plan.get("notify_schedule_holds"):
                destination = plan["slack_destination"]
                if status == "held_for_review" and hold_code:
                    kind = "scheduling_remaining" if recovering else "scheduling_hold"
                    queue_schedule_notice(sheet, request, destination, kind, hold_code, now)
                elif recovering and status in {"saved", "reused"} and ready_locale:
                    queue_schedule_notice(sheet, request, destination, "scheduling_ready", ready_locale, now)

            if status in {"saved", "reused", "existing_draft", "held_for_review"}:
                with journal:
                    journal.execute("INSERT INTO finished VALUES (?,?) ON CONFLICT(request) DO UPDATE SET status=excluded.status",
                                    (request, status))
                    if status == "held_for_review":
                        journal.execute("INSERT INTO held_evidence VALUES (?,?) ON CONFLICT(request) DO UPDATE SET message=excluded.message",
                                        (request, "v1:" + evidence))
            print(json.dumps({"request": request, "thread": thread,
                              "slots": [slot.isoformat() for slot in slots], **result}, ensure_ascii=False), flush=True)
    finally:
        journal.close()
    return 0
