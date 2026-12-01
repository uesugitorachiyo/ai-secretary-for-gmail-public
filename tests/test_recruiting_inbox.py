from types import SimpleNamespace
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import Mock

import pytest

from tests.localization_fixtures import JA_FIXTURE
from okf_memory.recruiting_inbox import HoldForReview, parse_conditions, process_inbox


NOW = datetime(2026, 11, 24, 19, tzinfo=timezone.utc)
CLEAR = (
    JA_FIXTURE["explicit_request"]
)


def test_explicit_mail_constraints_are_read_without_plan_dates():
    days, start, end, duration = parse_conditions(CLEAR, NOW)
    assert days == [date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 3), date(2026, 12, 4)]
    assert (start, end, duration) == (time(10), time(17), timedelta(hours=1))


@pytest.mark.parametrize("body", [
    JA_FIXTURE["ambiguous_request"],
    CLEAR.replace(JA_FIXTURE["pacific_time"], JA_FIXTURE["local_time"]),
    CLEAR + JA_FIXTURE["extra_condition"],
])
def test_ambiguous_or_additional_conditions_are_held(body):
    with pytest.raises(HoldForReview):
        parse_conditions(body, NOW)


def test_unapproved_sender_does_not_reach_draft_workflow(monkeypatch):
    sheet = Mock()
    sheet.routing_fenced.return_value = False
    request = "a" * 24
    sheet._table.return_value = [(2, {
        "request_id": request, "event_id": f"notice:{request}", "channel": "slack",
        "event_type": "action_needed", "destination": "slack-main", "state": "accepted",
    })]
    sheet.todo.return_value = [(2, {
        "request_id": request, "case": "recruiting", "kind": "reply_needed", "state": "open",
        "counterpart_address": "other@example.test", "opened_at": "2026-11-24T19:00:00Z",
    })]
    mailbox = Mock(identities={"owner@example.test"})
    draft = Mock()
    calendar = Mock()
    monkeypatch.setattr("okf_memory.recruiting_inbox.draft_from_line", draft)
    process_inbox(sheet, mailbox, {"recruiting": {"to": ["@example.test", "allow@example.test"]}},
                  calendar, {"interviewer_calendar": "second@example.test",
                             "not_before": "2026-11-24T18:00:00Z", "slack_destination": "slack-main"},
                  NOW, None)
    draft.assert_not_called()
    calendar.call.assert_not_called()


def test_natural_english_uses_pacific_receipt_date():
    from okf_memory.recruiting_inbox import relative_conditions

    # Monday UTC is still Sunday in the configured mail/calendar time zone.
    received = datetime(2026, 11, 23, 2, tzinfo=timezone.utc)
    body = "Could you suggest three one-hour interview slots for both interviewers next week on Tuesday or Thursday afternoon?"
    assert relative_conditions(body, received, ["en"]) == (
        [date(2026, 11, 24), date(2026, 11, 26)], timedelta(hours=1), "en",
    )
    suffix_form = body.replace("next week on Tuesday or Thursday afternoon", "on Tuesday or Thursday afternoon next week")
    assert relative_conditions(suffix_form, received, ["en"]) == relative_conditions(body, received, ["en"])
    with pytest.raises(HoldForReview):
        relative_conditions(body.replace("next week ", ""), received, ["en"])
    assert relative_conditions(body + " Thursday might be unavailable.", received, ["en"]) is None
    assert relative_conditions(body.replace("Tuesday or Thursday", "sometime"), received, ["en"]) is None


def test_japanese_is_optional():
    from okf_memory.recruiting_inbox import relative_conditions

    body = JA_FIXTURE["relative_request"]
    assert relative_conditions(body, NOW, ["en"]) is None
    assert relative_conditions(body, NOW, ["en", "ja"]) == (
        [date(2026, 12, 1), date(2026, 12, 3)], timedelta(hours=1), "ja",
    )


def test_scheduling_hold_reports_missing_conditions_in_request_language():
    from okf_memory.recruiting_inbox import missing_conditions

    assert missing_conditions(
        "Could you recommend a few times for the design interview next week?"
    ) == "en:weekdays,hours,duration"
    assert missing_conditions(
        JA_FIXTURE["missing_conditions_request"]
    ) == "ja:hours,duration"


def test_same_thread_clarification_supplies_missing_fields():
    from okf_memory.recruiting_inbox import clarification_body, merge_clarification, relative_conditions

    original = "Could you share three interview slots for both interviewers next week."
    update = clarification_body(
        "To clarify: Monday or Friday afternoons, 45 minutes.\n\n"
        "On Tue, Nov 24, 2026, A <sender@example.test>\nwrote:\n\n> Original request\n"
    )
    assert relative_conditions(merge_clarification(original, update), NOW, ["en"]) == (
        [date(2026, 11, 30), date(2026, 12, 4)], timedelta(minutes=45), "en",
    )
    original = JA_FIXTURE["clarifiable_request"]
    update = clarification_body(JA_FIXTURE["complete_clarification"])
    assert relative_conditions(merge_clarification(original, update), NOW, ["ja"]) == (
        [date(2026, 11, 30), date(2026, 12, 4)], timedelta(minutes=45), "ja",
    )
    assert merge_clarification(original, JA_FIXTURE["ambiguous_clarification"]) == JA_FIXTURE["ambiguous_clarification"]


def test_held_request_reopens_only_on_new_evidence(monkeypatch, tmp_path):
    import sqlite3

    request, thread, opening, clarification = "a" * 24, "b" * 16, "c" * 16, "d" * 16
    marker = tmp_path / "recruiting.complete"
    with sqlite3.connect(marker.with_suffix(".sqlite3")) as journal:
        journal.execute("CREATE TABLE finished (request TEXT PRIMARY KEY, status TEXT NOT NULL)")
        journal.execute("INSERT INTO finished VALUES (?, 'held_for_review')", (request,))
    row = {
        "request_id": request, "thread_id": thread, "case": "recruiting",
        "kind": "reply_needed", "state": "open", "counterpart_address": "allow@example.test",
        "opened_at": "2026-11-24T18:30:00Z", "opening_message_id": opening, "last_evidence_id": opening,
    }
    sheet = Mock()
    sheet.routing_fenced.return_value = False
    sheet.todo.return_value = [(2, row)]
    sheet._table.return_value = [(2, {
        "request_id": request, "event_id": f"notice:{request}", "channel": "slack",
        "event_type": "action_needed", "destination": "slack-main", "state": "accepted",
    })]
    writer = Mock(return_value={"gmail_draft": {"status": "saved"}})
    monkeypatch.setattr("okf_memory.recruiting_inbox.draft_from_line", writer)
    args = (sheet, Mock(identities={"owner@example.test"}), {"recruiting": {"to": ["allow@example.test"]}},
            Mock(), {"interviewer_calendar": "second@example.test",
                     "not_before": "2026-11-24T18:00:00Z", "slack_destination": "slack-main"}, NOW, marker)
    process_inbox(*args)
    writer.assert_not_called()
    row["last_evidence_id"] = clarification
    process_inbox(*args)
    writer.assert_called_once()
    assert writer.call_args.kwargs["expected_request"] == (request, thread)
    process_inbox(*args)
    writer.assert_called_once()


def test_explicit_clarification_requires_same_two_message_thread(monkeypatch):
    from okf_memory.recruiting_inbox import latest_explicit_clarification

    mailbox = SimpleNamespace(account="owner@example.test")
    request = {"thread_id": "a" * 16, "opening_message_id": "b" * 16}
    reader = Mock()
    thread = {"id": request["thread_id"], "messages": [
        {"id": request["opening_message_id"], "internalDate": "1"},
        {"id": "c" * 16, "internalDate": "2"},
    ]}
    reader._get.side_effect = lambda route, **kwargs: (
        {"emailAddress": mailbox.account} if route == ["getProfile"] else thread
    )
    read = Mock(return_value=("To clarify: Monday or Friday afternoon, 45 minutes.", NOW))
    monkeypatch.setattr("okf_memory.recruiting_inbox.GmailReader", lambda _: reader)
    monkeypatch.setattr("okf_memory.recruiting_inbox.read_message", read)
    assert latest_explicit_clarification(mailbox, request) == "c" * 16
    read.return_value = ("Is this still open?", NOW)
    assert latest_explicit_clarification(mailbox, request) is None
    thread["messages"].append({"id": "d" * 16, "internalDate": "3"})
    assert latest_explicit_clarification(mailbox, request) is None


def test_partial_clarifications_only_report_remaining_conditions():
    from okf_memory.recruiting_inbox import remaining_conditions

    assert remaining_conditions("en:weekdays,hours,duration", "Monday or Friday afternoons.") == "en:duration"
    assert remaining_conditions("ja:hours,duration", JA_FIXTURE["partial_hours"]) == "ja:duration"
    assert remaining_conditions("en:weekdays,hours,duration", "Monday or Monday afternoon.") == "en:weekdays,duration"
    assert remaining_conditions("en:hours,duration", "Afternoon or morning.") == "en:hours,duration"
    assert remaining_conditions("ja:duration", JA_FIXTURE["partial_duration"]) == "ja:confirm"


@pytest.mark.parametrize(("original", "followup", "initial", "remaining"), [
    ("Could you share three interview slots for both interviewers next week?",
     "To clarify: Monday or Friday afternoons.", "en:weekdays,hours,duration", "en:duration"),
    (JA_FIXTURE["clarifiable_request"],
     JA_FIXTURE["marked_partial_hours"], "ja:hours,duration", "ja:duration"),
])
def test_incomplete_followup_stays_held_on_replay(monkeypatch, tmp_path, original, followup, initial, remaining):
    import sqlite3

    from okf_memory.recruiting_inbox import NOTIFICATION_COLUMNS

    request, thread, opening, clarification = "a" * 24, "b" * 16, "c" * 16, "d" * 16
    marker = tmp_path / "recruiting.complete"
    row = {
        "request_id": request, "thread_id": thread, "case": "recruiting",
        "kind": "reply_needed", "state": "open", "counterpart_address": "allow@example.test",
        "opened_at": NOW.isoformat(), "opening_message_id": opening, "last_evidence_id": opening,
    }
    notices = [{
        "request_id": request, "event_id": f"notice:{request}", "channel": "slack",
        "event_type": "action_needed", "destination": "private", "state": "accepted",
        "delivery_key": "initial-action",
    }]
    sheet = Mock()
    sheet.routing_fenced.return_value = False
    sheet.todo.return_value = [(2, row)]
    sheet._table.side_effect = lambda *_: list(enumerate(notices, 2))
    sheet.workspace.call.side_effect = lambda _, __, body: notices.append(
        dict(zip(NOTIFICATION_COLUMNS, body["values"][0]))
    )
    write_draft = Mock()

    def draft_workflow(*args, body_from_report, **kwargs):
        write_draft(body_from_report(None, None))

    monkeypatch.setattr("okf_memory.recruiting_inbox.draft_from_line", draft_workflow)
    monkeypatch.setattr("okf_memory.recruiting_inbox.read_message", lambda *_: (original, NOW))
    monkeypatch.setattr("okf_memory.recruiting_inbox.read_request",
                        lambda *_: (original if row["last_evidence_id"] == opening else followup, NOW))
    args = (sheet, Mock(identities={"owner@example.test"}), {"recruiting": {"to": ["allow@example.test"]}},
            Mock(), {"interviewer_calendar": "second@example.test", "not_before": NOW.isoformat(),
                     "slack_destination": "private", "notify_schedule_holds": True}, NOW, marker)
    process_inbox(*args)
    row["last_evidence_id"] = clarification
    process_inbox(*args)
    process_inbox(*args)

    assert [(notice["event_type"], notice["content_version"]) for notice in notices[1:]] == [
        ("scheduling_hold", initial), ("scheduling_remaining", remaining),
    ]
    with sqlite3.connect(marker.with_suffix(".sqlite3")) as journal:
        assert journal.execute("SELECT status FROM finished").fetchall() == [("held_for_review",)]
    write_draft.assert_not_called()


def test_inbox_is_fenced_before_receipts_or_side_effects(monkeypatch):
    sheet, calendar, writer = Mock(), Mock(), Mock()
    sheet.routing_fenced.return_value = True
    monkeypatch.setattr("okf_memory.recruiting_inbox.draft_from_line", writer)
    assert process_inbox(sheet, Mock(), {}, calendar, {}, NOW, None) == 3
    sheet._table.assert_not_called()
    sheet.workspace.call.assert_not_called()
    calendar.call.assert_not_called()
    writer.assert_not_called()
