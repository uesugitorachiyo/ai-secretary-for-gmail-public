"""Daily card update by Gmail case label (M6b).

For each case in the Index tab, find the threads carrying the case's `Case/` label, then refresh
the case card from mail newer than its checkpoint, as the reference video's once-a-day update
does. Gmail access is read-only; the cards are Google Docs in the case folders the worker keeps in
the secretary folder. After a card is saved, what the card says to do and by when is copied to the
matching open ToDo rows (task and due_date), so the worker's To-Do List tab shows it (video 12:16).
"""

import argparse
import json
import re
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .brief import _action_id, classify
from .case_card import _docs_store, refresh_case
from .drive_memory import CardEditedOutside, CardWriteConflict, StorageInconsistentError, WorkspaceError
from .mail_reader import RUNNERS, BriefConfig, BriefConfigError, GmailReader, MailUnavailable, timestamp
from .models import ConcurrentWriterLockError
from .secretary_sheet import TASK_MAX, SecretarySheet, SheetError

MAX_CASE_THREADS = 100
_THREAD = re.compile(r"[0-9a-f]{6,32}")


def label_threads(reader, label_name):
    """Thread IDs carrying the label, through Gmail read methods only."""
    labels = reader._get(["labels", "list"]).get("labels", [])
    matches = [label["id"] for label in labels if label.get("name") == label_name]
    if len(matches) != 1:
        raise MailUnavailable(f"The label {label_name} was not found exactly once.")
    threads, token, pages = set(), None, 0
    while True:
        params = {"labelIds": [matches[0]], "maxResults": 100, **({"pageToken": token} if token else {})}
        result = reader._get(["threads", "list"], **params)
        for row in result.get("threads", []):
            if not isinstance(row.get("id"), str) or not _THREAD.fullmatch(row["id"]):
                raise MailUnavailable("Gmail returned an invalid thread ID.")
            threads.add(row["id"])
        token, pages = result.get("nextPageToken"), pages + 1
        if len(threads) > MAX_CASE_THREADS or (token and pages >= 5):
            raise MailUnavailable(f"The label {label_name} has more threads than one update reads.")
        if not token:
            return sorted(threads)


def case_config(base, case, name, threads):
    """The base mailbox settings, narrowed to one case and its labeled threads."""
    selected = frozenset(threads)
    return replace(base, thread_ids=selected, enrolled=selected, thread_cases={t: case for t in selected},
                   cases={case: {"name": name, "threads": sorted(selected)}}, label=None,
                   message_ids=frozenset(), case_labels={})


MAX_SLOTS = 5


def _task_text(actions):
    text = "; ".join(" ".join(str(a.get("action") or "").split()) for a in actions)
    text = text.lstrip("=+-@ ")
    return text if len(text) <= TASK_MAX else text[:TASK_MAX - 1].rstrip() + "…"


_THREAD_LINK = re.compile(r"https://mail\.google\.com/mail/u/\?authuser=[^#\s]+#all/([0-9a-f]{6,32})")
_KINDS = {"our_reply": "reply_needed", "waiting_on_other": "awaiting_reply"}


def _opening(base, case, action):
    """The opening message of a card action, found by recomputing its ID from each source."""
    for source in action.get("sources", []):
        for slot in range(1, MAX_SLOTS + 1):
            if _action_id(base, case, source.get("id"), slot) == action["id"]:
                return source
    return None


def _new_rows(base, case, actions, all_rows, now):
    """Open card actions whose opening message has no ToDo row at all, as new rows (one per message).

    The worker never saw mail from before its start time, so the card can know requests the To-Do List
    lacks (reference video 12:16: the card update adds the line). The row's ID is the card's action ID,
    the same hash the worker uses, so the worker tracks and closes it like its own.
    """
    known = {row["opening_message_id"] for row in all_rows if row["case"] == case}
    rows = {}
    for action in actions:
        source = _opening(base, case, action)
        link = _THREAD_LINK.fullmatch((source or {}).get("url") or "")
        if not source or not link or source["id"] in known or source["id"] in rows:
            continue
        stamp = now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        due = str(action.get("due_at") or "")[:10]
        rows[source["id"]] = {
            "request_id": action["id"], "case": case, "kind": _KINDS[action["state"]], "state": "open",
            "counterpart": "", "thread_link": link.group(0), "thread_id": link.group(1),
            "opening_message_id": source["id"], "opened_at": source["date"],
            "due_date": due if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due) else "",
            "last_evidence_id": source["id"], "updated_at": stamp,
            "subject": "", "counterpart_address": "", "snippet": "", "task": _task_text([action])}
    return list(rows.values())


def sync_tasks(sheet, report, now, base, add_missing=True):
    """Copy each complete card's open actions to the ToDo rows opened by the same message, and add rows
    for open actions whose opening message has none.

    The worker's request ID and the card's action ID are the same hash of account, case, opening
    message and slot, so a row matches the actions of its opening message exactly.
    """
    result = {"set": 0, "unchanged": 0, "without_row": 0, "added": 0, "closed": 0, "issues": []}
    try:
        all_rows = [row for _, row in sheet.todo()]
    except (SheetError, StorageInconsistentError, WorkspaceError) as error:
        result["issues"].append(f"The ToDo tab could not be read: {str(error)[:200]}")
        return result
    rows = [row for row in all_rows if row["state"] in ("open", "review")]
    additions = []
    for case, entry in report["cases"].items():
        if entry.get("status") != "complete":
            continue
        pending = {a["id"]: a for a in entry["actions"] if a.get("state") in ("our_reply", "waiting_on_other")}
        listed = {a["id"]: a for a in entry["actions"]}
        used = set()
        for row in (r for r in rows if r["case"] == case and r["opening_message_id"]):
            ids = [_action_id(base, case, row["opening_message_id"], slot) for slot in range(1, MAX_SLOTS + 1)]
            actions = [pending[i] for i in ids if i in pending]
            present = [listed[i] for i in ids if i in listed]
            if row["state"] == "open" and present and all(a.get("state") == "closed" for a in present):
                # Every item of this message on the card is closed: the row closes too, citing the newest source.
                # An item in review or any other state keeps the row, and review rows are left to the owner.
                done = present
                latest = max((s for a in done for s in a.get("sources", [])), key=lambda s: s.get("date") or "",
                             default=None)
                try:
                    if latest:
                        outcome = sheet.close_from_card(row["request_id"], latest.get("id"), now)
                        if outcome.get("status") == "queued":
                            result["queued"] = result.get("queued", 0) + 1
                        elif outcome["changed"]:
                            result["closed"] += 1
                except (SheetError, StorageInconsistentError, WorkspaceError) as error:
                    result["issues"].append(f"Request {row['request_id']}: {str(error)[:200]}")
                continue
            text = _task_text(actions)
            if not text:
                continue
            used.update(i for i in ids if i in pending)
            dues = sorted(str(a["due_at"])[:10] for a in actions if a.get("due_at") and re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", str(a["due_at"])[:10]))
            try:
                done = sheet.set_task(row["request_id"], text, dues[0] if dues else row["due_date"] or None, now)
                if done.get("status") == "queued":
                    result["queued"] = result.get("queued", 0) + 1
                else:
                    result["set" if done["changed"] else "unchanged"] += 1
            except (SheetError, StorageInconsistentError, WorkspaceError) as error:
                result["issues"].append(f"Request {row['request_id']}: {str(error)[:200]}")
        unmatched = [pending[i] for i in pending if i not in used]
        result["without_row"] += len(unmatched)
        if add_missing:
            additions += _new_rows(base, case, unmatched, all_rows, now)
    if additions:
        try:
            outcome = sheet.add_rows(additions)
            if isinstance(outcome, dict):
                result["queued"] = result.get("queued", 0) + outcome["queued"]
            else:
                result["added"] = len(outcome)
        except (SheetError, StorageInconsistentError, WorkspaceError) as error:
            result["issues"].append(f"New ToDo rows were not added: {str(error)[:200]}")
    return result


def update_cards(base, store, end, *, reader=None, classifier=classify, only=None, clock=time.monotonic, tasks=None):
    reader = reader or GmailReader(base)
    rows = [row for _, row in store.read_index() if row["case_id"] and (only is None or row["case_id"] in only)]
    report = {"as_of": end.isoformat(), "cases": {}, "complete": True}
    found = {}
    for row in rows:
        try:
            found[row["case_id"]] = label_threads(reader, row["label"])
        except MailUnavailable as error:
            found[row["case_id"]] = error
    owners = {}
    for case, threads in found.items():
        for thread in threads if isinstance(threads, list) else []:
            owners.setdefault(thread, set()).add(case)
    for row in rows:
        case, label, started = row["case_id"], row["label"], clock()
        threads = found[case]
        if isinstance(threads, MailUnavailable):
            entry = {"status": "partial", "issue": str(threads)}
        elif any(len(owners[t]) > 1 for t in threads):
            entry = {"status": "partial", "issue": "A thread carries more than one case label; resolve review first."}
        elif not threads:
            entry = {"status": "skipped", "issue": "No mail carries this label yet."}
        else:
            name = label.rsplit("/", 1)[-1]
            try:
                result = refresh_case(case_config(base, case, name, threads), case, end, None,
                                      classifier=classifier, storage=store, scope_label=label)
                entry = {"status": "complete", "threads": len(threads), "revision": result["revision"],
                         "new_bodies_read": result["new_bodies_read"],
                         "reopened_bodies_read": result["reopened_bodies_read"],
                         "open": sum(a["state"] != "closed" for a in result["actions"]),
                         "actions": result["actions"], "corrections": result["corrections"]}
            except (MailUnavailable, CardEditedOutside, CardWriteConflict) as error:
                entry = {"status": "partial", "issue": str(error)}
            except (StorageInconsistentError, ConcurrentWriterLockError, WorkspaceError) as error:
                entry = {"status": "partial", "issue": f"The card could not be verified or saved: {str(error)[:200]}"}
            except (OSError, ValueError, KeyError, TypeError) as error:
                entry = {"status": "partial", "issue": f"The card could not be verified or saved ({type(error).__name__})."}
        entry["elapsed_s"] = round(clock() - started, 1)
        report["cases"][case] = entry
        report["complete"] &= entry["status"] in ("complete", "skipped")
    if tasks is not None:
        report["tasks"] = sync_tasks(tasks, report, end, base)
        report["complete"] &= not report["tasks"]["issues"]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path, help="private mailbox settings (account, runners)")
    parser.add_argument("--docs-config", required=True, type=Path)
    parser.add_argument("--runner", choices=RUNNERS, default="claude")
    parser.add_argument("--as-of", help="ISO cutoff, defaulting to now")
    parser.add_argument("--case", action="append", help="limit to these case IDs")
    args = parser.parse_args(argv)
    try:
        base = BriefConfig.load(args.config, args.runner)
        end = timestamp(args.as_of) if args.as_of else datetime.now(timezone.utc)
        store = _docs_store(args.docs_config, base.account)
        report = update_cards(base, store, end, only=set(args.case) if args.case else None,
                              tasks=SecretarySheet(store.workspace, store.sheet_id))
    except (BriefConfigError, StorageInconsistentError, WorkspaceError) as error:
        print(f"Card update: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["complete"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
