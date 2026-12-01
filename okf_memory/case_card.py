"""Refresh a single local OKF case card from enrolled mailbox evidence."""

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .brief import _action_order, _summary, _validate, authored_text, build_brief, classify
from .gmail_connector import ConnectorReader
from .mail_reader import RUNNERS, BriefConfig, BriefConfigError, EnrolledGmailReader, Mail, MailUnavailable, SnapshotReader, timestamp
from .models import ConcurrentWriterLockError, MemoryCard, StorageInconsistentError
from .storage import OKFStorage
from .drive_memory import CardEditedOutside, CardWriteConflict, WorkspaceError


_CARD_VERSION = 4  # 4: relative deadlines resolved and action text in the chosen language


class IncompleteCardRefresh(MailUnavailable):
    def __init__(self, reason, last_verified):
        super().__init__(reason)
        self.last_verified = last_verified


class CardChangesNeedReview(MailUnavailable):
    pass


def load_triage(path, config, cutoff):
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.loads(stream.read(32769))
        if data["schema"] != "okf-triage-v1" or timestamp(data["as_of"]) != cutoff:
            raise ValueError()
        rows = {}
        for row in data["cases"]:
            case, state, digest = row["case"], row["state"], row["source_sha256"]
            if (case not in config.cases or case in rows
                    or state not in {"our_reply", "waiting_on_other", "closed", "review"}
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)):
                raise ValueError()
            rows[case] = row
        return rows
    except (OSError, KeyError, TypeError, ValueError):
        raise BriefConfigError("The Apps Script handoff has invalid cases, source digests or cutoff.") from None


def _action_key(row):
    return row["opening_id"], row["slot"]


def _correction_key(row):
    return row["previous_id"], row["correction_id"], row["previous_value"], row["current_value"]


def _checked(raw, config, messages):
    actions, corrections, _, issues, attachment_issues = _validate(raw, config, messages, None)
    if issues or attachment_issues or any(action["state"] == "review" for action in actions):
        raise CardChangesNeedReview("The case changes need review before the card can advance.")
    return actions, corrections


def _apply_changes(state, raw, config, messages, new_ids):
    actions, corrections = _checked(raw, config, messages)
    merged = {_action_key(row): row for row in state["actions"]}
    for item, action in zip(raw["actions"], actions):
        key = _action_key(item)
        refs = [ref["id"] for ref in action["sources"]]
        if new_ids.isdisjoint(refs) or (key not in merged and item["opening_id"] not in new_ids):
            raise MailUnavailable("An action change had no new evidence or stable opening action.")
        # Only persist the shared classification fields, with normalized display text.
        merged[key] = {"case": action["case"], "opening_id": key[0], "slot": key[1],
                       "state": action["state"], "action": action["action"],
                       "due_at": action["due_at"], "sources": refs}
        if "dependency" in action:
            merged[key]["dependency"] = action["dependency"]

    history = {_correction_key(row): row for row in state["corrections"]}
    for item, correction in zip(raw["corrections"], corrections):
        before, after = correction["sources"]
        if after["id"] not in new_ids:
            raise MailUnavailable("A correction lacked a newly read correction message.")
        row = {"case": correction["case"], "previous_id": before["id"], "correction_id": after["id"],
               "previous_value": correction["previous_value"], "current_value": correction["current_value"]}
        history[_correction_key(row)] = row
    return {"actions": list(merged.values()), "corrections": list(history.values())}


def _read_card_mail(config, case, end, known, checkpoint, last_verified, *, rebuild):
    since = None
    if config.adapter == "gmail-enrolled":
        snapshot = EnrolledGmailReader(config).read(end, case, retained=known, rebuild=rebuild)
    elif config.adapter == "gmail-connector":
        snapshot = ConnectorReader(config).read(end, case, retained=known, rebuild=rebuild)
    else:
        reader = SnapshotReader(config)
        since = reader.since
        snapshot = reader.read(end, case, known_ids=frozenset(known), reread_known=rebuild)
    # A null coverage boundary also means the retained source set could not be verified.
    if checkpoint and (snapshot.verified_through is None or snapshot.verified_through < checkpoint):
        last_verified = None
    if snapshot.issues or snapshot.verified_through != end:
        raise IncompleteCardRefresh(" ".join(snapshot.issues) or "The case coverage could not be verified.",
                                    last_verified)
    if checkpoint and since and since > checkpoint:
        raise IncompleteCardRefresh("The available mail starts after the previous card checkpoint.", last_verified)
    if any(message.direction == "unknown" for message in snapshot.messages):
        raise IncompleteCardRefresh("A message direction is uncertain.", last_verified)
    if rebuild and not known.keys() <= {message.source.ref_id for message in snapshot.messages}:
        raise IncompleteCardRefresh("The card could not reread every retained source.", last_verified)
    return snapshot


def _classify_changes(config, case, classifier, state, known, fresh, *, rebuild, hint=None):
    records = [{"id": ref, "case": case, "thread": m.thread, "date": m.date.isoformat(),
                "direction": m.direction, "text": authored_text(m.body)}
               for ref, m in sorted(fresh.items(), key=lambda item: (item[1].date, item[0]))]
    kwargs = {"triage_hint": hint} if hint else {}
    if rebuild and state["actions"]:
        # A rebuild reads every message afresh; the earlier keys only keep each obligation's opening and slot.
        kwargs["earlier_keys"] = [{key: row.get(key) for key in ("opening_id", "slot", "state", "action")}
                                  for row in state["actions"]]
    raw = classifier(config, records, None, prior_actions=state["actions"] if known and not rebuild else None,
                     **kwargs)
    base = {"actions": [], "corrections": []} if rebuild else state
    return _apply_changes(base, raw, config, known | fresh, fresh.keys())


def _refresh(storage, config, case, end, scope, classifier, triage, legacy_scope=None):
    previous = storage.read_card(case) if storage.card_exists(case) else None
    last_verified = None
    rebuild = False
    state, archive, metadata, known, checkpoint = {"actions": [], "corrections": []}, [], {}, {}, None
    if previous:
        stored = json.loads(previous.body_markdown)
        # A card first built from enrolled threads may move to a label scope once, when the stored
        # sources prove it was built for exactly those threads.
        migrated = legacy_scope is not None and stored["scope"] == legacy_scope(
            {item["thread"] for item in stored["messages"].values()})
        if (stored["scope"] != scope and not migrated) or stored["version"] not in (1, 2, 3, _CARD_VERSION):
            raise BriefConfigError("This card belongs to a different mailbox scope or format.")
        # Version 1 could fold acknowledgments into decisions. Older cards could
        # also omit replacements of answered requests. Recheck original evidence once.
        rebuild = stored["version"] < _CARD_VERSION
        checkpoint = timestamp(previous.verified_at)
        if end < checkpoint:
            raise BriefConfigError("The cutoff precedes the case card's verified checkpoint.")
        state, archive, metadata = stored["state"], stored["prior_revisions"], stored["messages"]
        for ref in previous.source_refs:
            item = metadata[ref.ref_id]
            known[ref.ref_id] = Mail(ref, item["thread"], timestamp(ref.date), item["direction"], "", item["url"])
        actions, corrections = _checked({**state, "attachment_facts": []}, config, known)
        last_verified = {"verified_through": previous.verified_at, "revision": previous.revision,
                         "actions": actions, "corrections": corrections}

    snapshot = _read_card_mail(config, case, end, known, checkpoint, last_verified, rebuild=rebuild)
    fresh = {m.source.ref_id: m for m in snapshot.messages}
    repeated_reads = 0
    received = snapshot.connector_messages_received
    hint = None
    triage_status = None
    if triage:
        digest = sha256("\n".join([config.account, case, *sorted(fresh)]).encode()).hexdigest()
        triage_status = "source_mismatch"
        if fresh and not rebuild and digest == triage["source_sha256"]:
            triage_status = "review" if triage["state"] == "review" else "used"
            if triage_status == "used":
                hint = triage["state"]
    changed = state
    if fresh:
        try:
            try:
                changed = _classify_changes(config, case, classifier, state, known, fresh, rebuild=rebuild, hint=hint)
            except CardChangesNeedReview:
                if not known or rebuild:
                    raise
                # Summarized state may be insufficient to identify a predecessor.
                # Check the same enrolled originals once before asking for review.
                replay = _read_card_mail(config, case, end, known, checkpoint, last_verified, rebuild=True)
                reloaded = {m.source.ref_id: m for m in replay.messages}
                if reloaded.keys() != known.keys() | fresh.keys():
                    raise MailUnavailable("The case source set changed during review.")
                repeated_reads = len(fresh)
                if received is not None:
                    received += replay.connector_messages_received
                fresh, rebuild = reloaded, True
                changed = _classify_changes(config, case, classifier, state, known, fresh, rebuild=True)
            if rebuild:
                if not {_action_key(row) for row in state["actions"]} <= {
                        _action_key(row) for row in changed["actions"]}:
                    raise MailUnavailable("A previously tracked action was omitted during the card upgrade.")
                rebuilt_pairs = {(row["previous_id"], row["correction_id"]) for row in changed["corrections"]}
                changed["corrections"].extend(row for row in state["corrections"]
                                              if (row["previous_id"], row["correction_id"]) not in rebuilt_pairs)
        except IncompleteCardRefresh:
            raise
        except MailUnavailable as error:
            raise IncompleteCardRefresh(str(error), last_verified) from error
        for ref, message in fresh.items():
            metadata[ref] = {"thread": message.thread, "direction": message.direction, "url": message.url}

    messages = known | fresh
    revision = previous.revision if previous else 1
    if previous and changed != state:
        archive.append({"revision": revision, "verified_through": previous.verified_at, **state})
        revision += 1
    actions, corrections = _checked({**changed, "attachment_facts": []}, config, messages)
    if not previous or rebuild or fresh or end != checkpoint:
        card = MemoryCard(case, config.cases[case]["name"], f"{len(actions)} source-linked action(s).",
                          ["fictional-case" if config.adapter == "fixture" else "gmail-case"], source_refs=[message.source for message in messages.values()],
                          created_at=previous.created_at if previous else end.isoformat(),
                          updated_at=end.isoformat(), verified_at=end.isoformat(), revision=revision,
                          body_markdown=json.dumps({"version": _CARD_VERSION, "scope": scope, "messages": metadata,
                                                  "state": changed, "prior_revisions": archive},
                                                 indent=2, ensure_ascii=False))
        storage.write_card(card)
    return {"case": case, "coverage": "complete", "verified_through": end.isoformat(), "revision": revision,
            **({"triage_status": triage_status} if triage_status else {}),
            **({"connector_messages_received": received} if received is not None else {}),
            "new_bodies_read": len(fresh.keys() - known.keys()),
            "reopened_bodies_read": len(fresh.keys() & known.keys()) + repeated_reads,
            "actions": actions, "corrections": corrections,
            "prior_revisions": [entry["revision"] for entry in archive]}


def refresh_case(config, case, end, root, classifier=classify, *, triage=None, storage=None, scope_label=None):
    """Refresh one case card. `storage` replaces the local Markdown store, for example with
    drive_memory.DocsCardStore; `root` is then unused. With `scope_label`, the card belongs to the
    case's Gmail label rather than to a fixed thread list, so a new thread in the case is new mail."""
    if config.adapter not in ("fixture", "gmail-connector", "gmail-enrolled"):
        raise BriefConfigError("Case cards require a fixture or an enrolled Gmail reader.")
    if config.adapter != "fixture" and end > datetime.now(timezone.utc):
        raise BriefConfigError("Gmail coverage cannot extend to a future cutoff.")
    threads = {thread for thread, owner in config.thread_cases.items() if owner == case}
    if not threads or not threads <= config.enrolled or config.label or config.message_ids or config.case_labels:
        raise BriefConfigError("Enroll the case's explicit threads for card refresh.")
    origin = str(config.fixture.resolve()) if config.adapter == "fixture" else config.adapter
    def thread_scope(case_threads):
        return sha256(json.dumps([origin, config.account, case, sorted(case_threads),
                                  sorted(config.identities), sorted(config.exclude_labels)]).encode()).hexdigest()

    legacy_scope = None
    scope = thread_scope(threads)
    if scope_label is not None:
        if not isinstance(scope_label, str) or not scope_label.strip():
            raise BriefConfigError("A label scope needs the case's label name.")
        scope = sha256(json.dumps([origin, config.account, case, "label", scope_label,
                                   sorted(config.identities), sorted(config.exclude_labels)]).encode()).hexdigest()
        legacy_scope = thread_scope
    if storage is None:
        storage = OKFStorage(root)
        storage.card_path(case)
        storage.root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    storage.acquire_lock(holder="case-card-refresh")
    try:
        return _refresh(storage, config, case, end, scope, classifier, triage, legacy_scope)
    finally:
        storage.release_lock()


def build_card_brief(config, end, case, root, *, triage=None, storage=None):
    """Refresh selected cards and read the remaining enrolled cases directly."""
    if config.adapter not in ("gmail-connector", "gmail-enrolled"):
        raise BriefConfigError("The mixed morning brief requires an enrolled Gmail reader.")
    card_cases = [case] if case else sorted(config.cases)
    other_threads = {t: c for t, c in config.thread_cases.items() if c not in card_cases}
    other_config = replace(config, thread_cases=other_threads, thread_ids=frozenset(other_threads),
                           enrolled=config.enrolled.intersection(other_threads),
                           cases={c: details for c, details in config.cases.items() if c not in card_cases})
    report = build_brief(other_config, end)
    scope = report["scope"]
    scope.update(case_ids=sorted(config.cases), older_enrolled_threads=len(config.enrolled))
    scope["case_cards"] = []
    for card_case in card_cases:
        try:
            hint = (triage or {}).get(card_case)
            extra = {"storage": storage} if storage is not None else {}
            card = refresh_case(config, card_case, end, root, **({"triage": hint} if hint else {}), **extra)
            issue = None
        except BriefConfigError:
            raise
        except (MailUnavailable, ConcurrentWriterLockError, StorageInconsistentError, WorkspaceError, OSError, ValueError, KeyError, TypeError) as error:
            card = None
            issue = str(error) if isinstance(error, (MailUnavailable, CardEditedOutside, CardWriteConflict)) else "The card could not be verified or saved."
        if card is None:
            report["coverage"] = "partial"
            report["verified_through"] = None
            report["issues"].append(f"{config.cases[card_case]['name']}: {issue}")
            report["review"].append({"case": card_case, "state": "unknown", "action": "Verify the case card.", "sources": []})
        else:
            groups = {"our_reply": "ours", "waiting_on_other": "theirs", "closed": "closed"}
            for action in card["actions"]:
                report[groups[action["state"]]].append(action)
            report["corrections"].extend(card["corrections"])
            scope["messages_read"] += card["new_bodies_read"] + card["reopened_bodies_read"]
            entry = {key: card[key] for key in (
                "case", "revision", "new_bodies_read", "reopened_bodies_read", "connector_messages_received"
            )}
            scope["case_cards"].append(entry)
            if "triage_status" in card:
                entry["triage_status"] = card["triage_status"]
            if case:
                scope["case_card"] = entry
    for group in ("ours", "theirs", "closed"):
        report[group].sort(key=_action_order)
    report["summary"] = _summary(report)
    return report


def _docs_store(path, account):
    from .drive_memory import DocsCardStore, GWSWorkspace
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.loads(stream.read(4097))
        return DocsCardStore(GWSWorkspace(data["gws_config_dir"]), data["folder_id"], data["sheet_id"], account)
    except (OSError, KeyError, TypeError, ValueError):
        raise BriefConfigError("The Docs card configuration needs folder_id, sheet_id and gws_config_dir.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--case", required=True)
    parser.add_argument("--as-of", help="ISO cutoff, defaulting to the current time")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--store", type=Path, help="local Markdown card store")
    target.add_argument("--docs-config", type=Path,
                        help="private JSON with folder_id, sheet_id and gws_config_dir for Google Docs cards")
    parser.add_argument("--runner", choices=RUNNERS, default="claude")
    args = parser.parse_args()
    try:
        config = BriefConfig.load(args.config, args.runner)
        end = timestamp(args.as_of) if args.as_of else datetime.now(timezone.utc)
        args.as_of = args.as_of or end.isoformat()
        storage = _docs_store(args.docs_config, config.account) if args.docs_config else None
        result = refresh_case(config, config.case_id(args.case), end, args.store, storage=storage)
    except BriefConfigError as error:
        print(f"Case card configuration error: {error}", file=sys.stderr)
        return 2
    except (MailUnavailable, ConcurrentWriterLockError, StorageInconsistentError, WorkspaceError, OSError, ValueError, KeyError, TypeError) as error:
        issue = str(error) if isinstance(error, (MailUnavailable, CardEditedOutside, CardWriteConflict)) else "The card could not be verified or saved."
        print(json.dumps({"case": args.case, "requested_as_of": args.as_of, "coverage": "partial",
                          "current_status": "unknown", "issue": issue,
                          "last_verified": error.last_verified if isinstance(error, IncompleteCardRefresh) else None}))
        return 3
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
