from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.localization_fixtures import JA_FIXTURE
from okf_memory.recruiting_draft import candidate_slots, enrolled_request, run
from okf_memory.secretary_sheet import SheetError


def test_slack_delivery_gates_calendar_and_existing_writer(monkeypatch):
    request = "a" * 24
    plan = {
        "request_id": request, "thread_id": "b" * 16,
        "interviewer_calendar": "second@example.test",
        "candidate_dates": ["2026-11-30", "2026-12-01", "2026-12-03"],
        "slack_destination": "slack-main", "reply_template": "Available times:\n{slots}",
    }
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    mailbox = SimpleNamespace(identities={"primary@example.test"})
    sheet = Mock()
    sheet.routing_fenced.return_value = False
    calendar = Mock()
    writer = Mock(return_value={"gmail_draft": {"status": "reused"}})
    monkeypatch.setattr("okf_memory.recruiting_draft.draft_from_line", writer)
    receipt = {
        "request_id": request, "event_id": f"notice:{request}", "destination": "slack-main",
        "channel": "slack", "event_type": "action_needed", "state": "retry",
    }
    sheet._table.return_value = [(2, receipt)]
    assert run(sheet, mailbox, {}, calendar, plan, now) == {"status": "waiting_for_slack"}
    calendar.call.assert_not_called()
    writer.assert_not_called()
    receipt["state"] = "accepted"
    calendar.call.return_value = {"calendars": {
        "primary": {"busy": [{"start": "2026-11-30T10:00:00-08:00", "end": "2026-11-30T11:00:00-08:00"}]},
        "second@example.test": {"busy": [{"start": "2026-12-01T10:00:00-08:00", "end": "2026-12-01T12:00:00-08:00"}]},
    }}
    result = run(sheet, mailbox, {}, calendar, plan, now)
    assert result["slots"] == [
        "2026-11-30T11:00:00-08:00", "2026-12-01T12:00:00-08:00", "2026-12-03T10:00:00-08:00",
    ]
    assert result["status"] == "reused"
    assert writer.call_args.kwargs["expected_request"] == (request, plan["thread_id"])
    assert JA_FIXTURE["expected_slot"] in writer.call_args.kwargs["body"]


def test_missing_shared_calendar_cannot_create_candidates():
    calendar = Mock()
    calendar.call.return_value = {"calendars": {
        "primary": {"busy": []},
        "second@example.test": {"errors": [{"reason": "notFound"}], "busy": []},
    }}
    with pytest.raises(ValueError, match="incomplete"):
        candidate_slots(calendar, "second@example.test", [date(2026, 11, 30)])


def test_auto_enrollment_matches_exact_new_request():
    sheet = Mock()
    sheet.routing_fenced.return_value = False
    plan = {"subject": "Interview pilot A", "counterpart": "recruiter@example.test",
            "not_before": "2026-11-24T18:30:00+00:00"}
    row = {
        "case": "recruiting", "kind": "reply_needed", "state": "open",
        "subject": "Interview pilot A", "counterpart_address": "recruiter@example.test",
        "request_id": "a" * 24, "thread_id": "b" * 16,
        "opened_at": "2026-11-24T18:45:00Z",
    }
    sheet.todo.return_value = [
        (2, {**row, "opened_at": "2026-11-24T18:25:00Z"}),
        (3, {**row, "subject": "Interview pilot B"}),
    ]
    assert enrolled_request(sheet, plan) is None
    sheet.todo.return_value.append((4, row))
    assert enrolled_request(sheet, plan) == (row["request_id"], row["thread_id"])
    sheet.todo.return_value.append((5, {**row, "request_id": "c" * 24}))
    with pytest.raises(SheetError, match="More than one recruiting request"):
        enrolled_request(sheet, plan)


def test_two_day_request_can_use_three_distinct_nonoverlapping_slots():
    calendar = Mock()
    calendar.call.return_value = {"calendars": {
        "primary": {"busy": []},
        "second@example.test": {"busy": [
            {"start": "2026-12-01T12:00:00-08:00", "end": "2026-12-01T17:00:00-08:00"},
            {"start": "2026-12-03T14:00:00-08:00", "end": "2026-12-03T16:00:00-08:00"},
        ]},
    }}
    from datetime import time
    slots = candidate_slots(calendar, "second@example.test", [date(2026, 12, 1), date(2026, 12, 3)],
                            time(12), time(17), allow_same_day=True)
    assert [(slot.day, slot.hour) for slot in slots] == [(3, 12), (3, 13), (3, 16)]


def test_explicit_plan_is_fenced_before_any_receipt_calendar_or_draft(monkeypatch):
    sheet, calendar, writer = Mock(), Mock(), Mock()
    sheet.routing_fenced.return_value = True
    monkeypatch.setattr("okf_memory.recruiting_draft.draft_from_line", writer)
    assert run(sheet, Mock(), {}, calendar, {}, datetime.now(timezone.utc)) == {"status": "routing_held"}
    sheet._table.assert_not_called()
    calendar.call.assert_not_called()
    writer.assert_not_called()
