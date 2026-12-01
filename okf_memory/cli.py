"""Command line interface for OKF Shared Memory prototype."""

import argparse
import sys
import json
import os
import tempfile
from pathlib import Path
from typing import List
from datetime import datetime, timezone

# Ensure package root is in sys.path for direct script execution
_pkg_root = Path(__file__).resolve().parent.parent
if str(_pkg_root) not in sys.path:
    sys.path.insert(0, str(_pkg_root))

from okf_memory.models import CardStatus, SourceRef, SourceVerificationState, StorageInconsistentError
from okf_memory.engine import OKFEngine, ConcurrencyConflictError
from okf_memory.gws_investigation import (
    check_gws_installed,
    check_gws_auth_status,
    run_gws_drive_dry_run,
    get_oauth_scope_analysis,
)


def _write_private_proposal(path: Path, content: str) -> None:
    """Atomically write a proposal with private POSIX file permissions."""
    path = Path(path)
    if path.is_symlink():
        raise StorageInconsistentError("Refusing a symlinked proposal destination.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".proposal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def get_default_store_path() -> Path:
    return Path(__file__).resolve().parent.parent / "OKF-Memory"


def main():
    parser = argparse.ArgumentParser(description="OKF Shared Memory CLI Prototype")
    parser.add_argument("--store", type=Path, default=get_default_store_path(), help="Path to OKF-Memory store directory")

    subparsers = parser.add_subparsers(dest="command", required=True)

    from okf_memory.brief import add_commands, run_command

    add_commands(subparsers)

    # init
    subparsers.add_parser("init", help="Initialize OKF-Memory directory idempotently")

    # list
    p_list = subparsers.add_parser("list", help="List cards in storage")
    p_list.add_argument("--allow-incomplete", action="store_true", help="Allow partial results if corrupt/unreadable cards exist")

    # search
    p_search = subparsers.add_parser("search", help="Search cards by keyword")
    p_search.add_argument("query", type=str, help="Search query string")
    p_search.add_argument("--allow-incomplete", action="store_true", help="Allow partial results if corrupt/unreadable cards exist")

    # read
    p_read = subparsers.add_parser("read", help="Read full card with provenance and history")
    p_read.add_argument("card_id", type=str, help="Card ID (e.g. okf-0001)")

    # check
    subparsers.add_parser("check", help="Run structural and integrity checks")

    # recover
    subparsers.add_parser("recover", help="Roll back and recover an interrupted transaction")

    # populate-fixtures
    subparsers.add_parser("populate-fixtures", help="Populate store with 10 diverse fictional cards")

    # gws-info
    subparsers.add_parser("gws-info", help="Inspect GWS CLI installation, auth status, dry-run, and scope guidelines")

    # drive-status
    subparsers.add_parser("drive-status", help="Inspect Google Drive adapter status and authentication boundaries")

    # mock-drive-demo
    subparsers.add_parser("mock-drive-demo", help="Run reproducible fictional-data Drive trial against Mock Drive adapter")

    # propose-supersede
    p_sup = subparsers.add_parser("propose-supersede", help="Propose a superseding correction to an existing card")
    p_sup.add_argument("--target", type=str, required=True, help="Target card ID to supersede (e.g. okf-0001)")
    p_sup.add_argument("--expected-revision", type=int, required=True, help="Expected revision of target card")
    p_sup.add_argument("--title", type=str, required=True, help="New card title")
    p_sup.add_argument("--summary", type=str, required=True, help="New card summary")
    p_sup.add_argument("--decision", type=str, required=True, help="New decision")
    p_sup.add_argument("--reason", type=str, required=True, help="Reason for correction")
    p_sup.add_argument("--tags", type=str, default="", help="Comma-separated tags")
    p_sup.add_argument("--body", type=str, default="", help="Markdown body content")
    p_sup.add_argument("--source-ref-id", type=str, required=True, help="Source reference ID")
    p_sup.add_argument("--source-type", type=str, default="email_header", help="Source type")
    p_sup.add_argument("--source-date", type=str, default=None, help="Source date (ISO, e.g. 2026-11-06T14:30:00Z; omit if unknown)")
    p_sup.add_argument("--source-origin", type=str, required=True, help="Source origin / sender")
    p_sup.add_argument("--source-details", type=str, default="", help="Source details / subject")
    p_sup.add_argument("--out", type=Path, default=None, help="Output path for proposal JSON")

    # approve-proposal
    p_app = subparsers.add_parser("approve-proposal", help="Simulate reviewer approval for proposal with digest")
    p_app.add_argument("--proposal", type=Path, required=True, help="Path to proposal JSON")
    p_app.add_argument("--approver", type=str, default="simulated_reviewer", help="Approver role/identifier")
    p_app.add_argument("--statement", type=str, default=None, help="Approval statement (defaults to simulated review record)")

    # commit-supersede
    p_com = subparsers.add_parser("commit-supersede", help="Commit an approved supersession proposal")
    p_com.add_argument("--proposal", type=Path, required=True, help="Path to approved proposal JSON")
    p_com.add_argument("--actor", type=str, default="antigravity", help="Agent or actor executing commit")

    args = parser.parse_args()
    if args.command in ("morning-brief", "case-status"):
        sys.exit(run_command(args))
    engine = OKFEngine(args.store)

    if args.command == "init":
        created = engine.initialize()
        status_msg = "Initialized new OKF storage" if created else "OKF storage already initialized"
        print(f"[{status_msg}] at {args.store}")

    elif args.command == "list":
        try:
            cards = engine.storage.list_all_cards(raise_on_corrupt=not args.allow_incomplete)
        except StorageInconsistentError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        if not cards:
            print("No cards found.")
            return
        print(f"Found {len(cards)} card(s):")
        for c in cards:
            status_tag = f"[{c.status.value.upper()}]"
            replaces = f" (replaces {c.supersedes})" if c.supersedes else ""
            replaced_by = f" (superseded by {c.superseded_by})" if c.superseded_by else ""
            print(f"- {c.id}: {c.title} {status_tag} r{c.revision}{replaces}{replaced_by}")

    elif args.command == "search":
        try:
            result = engine.search(args.query, fail_closed=not args.allow_incomplete)
        except StorageInconsistentError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Query: '{args.query}' | Matches: {result.total_matches}")
        if result.is_incomplete:
            print(f"\n[WARNING: INCOMPLETE RESULTS] Storage contains {len(result.unreadable_cards)} unreadable card(s): {result.unreadable_cards}")
            print("Unreadable cards could not be evaluated. Run 'okf_memory check' for diagnostics.")
        if result.is_empty:
            print("Status: NOT FOUND in indexed cards. (Note: zero results does not prove nonexistence; check queries).")
            return

        if result.active_cards:
            print("\nActive Cards:")
            for c in result.active_cards:
                print(f"  * {c.id}: {c.title} (r{c.revision})")
                print(f"    Summary: {c.summary}")
                print(f"    Tags: {', '.join(c.tags)}")

        if result.superseded_cards:
            print("\nSuperseded Cards (Historical/Replaced):")
            for c in result.superseded_cards:
                print(f"  * [SUPERSEDED] {c.id}: {c.title} -> superseded by {c.superseded_by}")
                print(f"    Summary: {c.summary}")

        if result.archived_cards:
            print("\nArchived Cards:")
            for c in result.archived_cards:
                print(f"  * [ARCHIVED] {c.id}: {c.title}")

    elif args.command == "read":
        try:
            info = engine.read_card_with_provenance(args.card_id)
            print(json.dumps(info, indent=2, ensure_ascii=False))
            if info.get("has_unavailable_correction_links"):
                print("\n[WARNING: RETRIEVAL INTEGRITY COMPROMISED - UNAVAILABLE CORRECTION LINK(S)]", file=sys.stderr)
                if info.get("predecessor_link_state") in ("missing", "unreadable"):
                    print(f"  * Predecessor ({info.get('predecessor_link_state')}): {info.get('predecessor_link_error')}", file=sys.stderr)
                if info.get("successor_link_state") in ("missing", "unreadable", "unspecified"):
                    print(f"  * Successor ({info.get('successor_link_state')}): {info.get('successor_link_error')}", file=sys.stderr)
                print(f"  * Note: {info.get('retrieval_integrity_note')}", file=sys.stderr)
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "check":
        report = engine.check_integrity()
        print("OKF Memory Integrity Report:")
        print(f"  Valid: {report['valid']}")
        print(f"  Card Count: {report['card_count']}")
        print(f"  Errors ({len(report['errors'])}):")
        for err in report["errors"]:
            print(f"    - {err}")
        print(f"  Warnings ({len(report['warnings'])}):")
        for warn in report["warnings"]:
            print(f"    - {warn}")

    elif args.command == "recover":
        res = engine.recover_transaction()
        if res.get("rolled_back"):
            print(f"[RECOVERY SUCCESS] Rolled back interrupted transaction {res.get('tx_id')}")
        else:
            print(f"[RECOVERY SKIPPED] {res.get('reason')}")

    elif args.command == "populate-fixtures":
        from fixtures.fictional_dataset import get_fictional_initial_cards
        engine.initialize()
        fixtures = get_fictional_initial_cards()
        for c in fixtures:
            if not engine.storage.card_exists(c.id):
                prop = engine.propose_create(
                    title=c.title,
                    summary=c.summary,
                    tags=c.tags,
                    source_refs=c.source_refs,
                    decision=c.decision,
                    reason=c.reason,
                    body_markdown=c.body_markdown,
                )
                prop.proposed_card.id = c.id
                prop.approve(approver="fixture_loader")
                engine.commit_create(prop, actor="fixture_loader")
        print(f"Loaded {len(fixtures)} fictional cards into {args.store}")

    elif args.command == "gws-info":
        print("=== Google Workspace CLI (GWS CLI) Inspection ===")
        installed = check_gws_installed()
        print(f"GWS Binary Installed: {installed.get('installed')} ({installed.get('version') or 'N/A'})")
        auth = check_gws_auth_status()
        print(f"GWS Local Auth Method: {auth.get('auth_method')}")
        dry_run = run_gws_drive_dry_run()
        print(f"GWS Drive Dry Run Test: {'SUCCESS' if dry_run.get('dry_run_success') else 'FAILED'}")
        if dry_run.get("output"):
            print(f"Dry Run API Call Target: {dry_run['output'].get('method')} {dry_run['output'].get('url')}")
        print("\nOAuth Scopes and Consent Analysis:")
        scopes = get_oauth_scope_analysis()
        for k, v in scopes["scopes"].items():
            print(f"  - {v['name']}: {v['scope']}")
            print(f"    Description: {v['description']}")
            print(f"    Recommendation Note: {v['pros']}")

    elif args.command == "drive-status":
        from okf_memory.drive_adapter import GWSDriveAdapter
        adapter = GWSDriveAdapter()
        status = adapter.check_connection()
        print("=== Google Drive Adapter Status (GWS CLI) ===")
        print(f"Connected: {status.is_connected}")
        print(f"Auth Method: {status.auth_method}")
        print(f"Is Mock: {status.is_mock}")
        print(f"Required Scope: {status.required_scope}")
        print(f"Diagnostic: {status.diagnostic_message}")
        print("\nNote: Without active human OAuth consent, all Drive mutating and network calls fail closed.")

    elif args.command == "mock-drive-demo":
        from okf_memory.drive_adapter import MockDriveAdapter, DriveSyncWorkflow
        from fixtures.fictional_dataset import get_fictional_initial_cards
        print("=== Reproducible Fictional-Data Google Drive Trial ===")
        mock_adapter = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = DriveSyncWorkflow(mock_adapter)
        fixtures = get_fictional_initial_cards()
        sample_card = fixtures[0]

        # 1. Generate proposal
        prop = engine.propose_create(
            title=sample_card.title,
            summary=sample_card.summary,
            tags=sample_card.tags,
            source_refs=sample_card.source_refs,
            decision=sample_card.decision,
            reason=sample_card.reason,
            body_markdown=sample_card.body_markdown,
        )
        print(f"1. Proposal generated: {prop.proposal_id}")
        digest = prop.compute_digest()
        print(f"   Digest: {digest}")

        # 2. Human approval simulation with tamper-evident digest
        approval_rec = prop.approve(approver="fictional_reviewer", statement="Verified fictional milestone deadline")
        print(f"2. Proposal approved by: {approval_rec.approver}")
        print(f"   Approval verification check: {prop.is_verified_approval()}")

        # 3. Export to Drive with lease
        print("3. Exporting to Mock Google Drive with lease file and ETag checks...")
        receipt = workflow.export_approved_proposal(prop, actor="antigravity_prototype")
        print("   Result receipt:")
        print(json.dumps(receipt, indent=4))
        print("\n[IS_MOCK: TRUE] This trial executed in an isolated in-memory simulated Drive environment.")
        print("[IS_MOCK: TRUE] No cloud writes or network calls were made.")

    elif args.command == "propose-supersede":
        tags_list = [t.strip() for t in args.tags.split(",") if t.strip()]
        source_date = args.source_date.strip() if (args.source_date and args.source_date.strip()) else None
        new_source = SourceRef(
            ref_id=args.source_ref_id,
            source_type=args.source_type,
            date=source_date,
            origin=args.source_origin,
            verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            details=args.source_details,
        )

        try:
            prop, old_card = engine.propose_supersede(
                target_card_id=args.target,
                expected_revision=args.expected_revision,
                new_title=args.title,
                new_summary=args.summary,
                new_tags=tags_list,
                new_source_refs=[new_source],
                correction_reason=args.reason,
                new_decision=args.decision,
                new_body_markdown=args.body,
            )
        except ConcurrencyConflictError as e:
            print(f"[REVISION CONFLICT ERROR] {e}", file=sys.stderr)
            sys.exit(1)

        digest = prop.compute_digest()
        out_path = args.out
        if not out_path:
            prop_dir = args.store / ".proposals"
            prop_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            out_path = prop_dir / f"{prop.proposal_id}.json"

        _write_private_proposal(out_path, json.dumps(prop.to_dict(), indent=2, ensure_ascii=False))

        print("================== PROPOSAL PREVIEW ==================")
        print(f"Proposal ID: {prop.proposal_id}")
        print(f"Action: supersede (Target: {args.target}, expected r{args.expected_revision})")
        print(f"Target Current Title: '{old_card.title}' (r{old_card.revision})")
        print(f"Proposed Successor: {prop.proposed_card.id}: {prop.proposed_card.title}")
        print(f"Proposed Summary: {prop.proposed_card.summary}")
        print(f"Proposed Decision: {prop.proposed_card.decision}")
        print(f"Reason: {prop.reason}")
        print(f"Source: {new_source.ref_id} ({new_source.origin}) | Source Date: {new_source.date or 'UNKNOWN/NULL'}")
        if not prop.proposed_card.body_markdown.strip():
            print("Proposed Body: (omitted/empty)")
            if old_card.body_markdown.strip():
                print(f"  [WARNING: OMITTED SUCCESSOR BODY] Predecessor '{old_card.id}' has body content:")
                print(f"    '{old_card.body_markdown.strip()}'")
                print(f"  Predecessor facts/deliverables are NOT assumed valid without review and were not copied.")
                print(f"  Predecessor body remains preserved and accessible via card '{old_card.id}'.")
        else:
            print(f"Proposed Body:\n{prop.proposed_card.body_markdown.strip()}")
        for w in getattr(prop, "warnings", []):
            print(f"Warning: {w}")
        for w in prop.duplicate_warnings:
            if w not in getattr(prop, "warnings", []):
                print(f"Duplicate Warning: {w}")
        print(f"Proposal Digest: {digest}")
        print("Status: AWAITING_APPROVAL")
        print(f"Proposal saved to: {out_path}")
        print(f"Next step: review and approve via:")
        print(f"  python3 okf_memory/cli.py --store {args.store} approve-proposal --proposal {out_path}")
        print("======================================================")

    elif args.command == "approve-proposal":
        from okf_memory.models import Proposal
        if not args.proposal.is_file():
            print(f"Error: Proposal file not found at {args.proposal}", file=sys.stderr)
            sys.exit(1)

        data = json.loads(args.proposal.read_text(encoding="utf-8"))
        prop = Proposal.from_dict(data)
        approval_rec = prop.approve(
            approver=args.approver,
            statement=args.statement,
            is_simulated=True,
        )

        _write_private_proposal(args.proposal, json.dumps(prop.to_dict(), indent=2, ensure_ascii=False))
        print("[SIMULATED REVIEW APPROVAL RECORDED]")
        print("Note: This is simulated approval for local agent verification; it does not constitute actual human authorization or consent.")
        print(f"Proposal ID: {prop.proposal_id}")
        print(f"Approver: {approval_rec.approver}")
        print(f"Statement: {approval_rec.statement}")
        print(f"Approved Digest: {approval_rec.approved_digest}")
        print(f"Approval Verification Passed: {prop.is_verified_approval()}")
        print(f"Is Simulated: {approval_rec.is_simulated}")
        print("Status: APPROVED_READY_TO_COMMIT")
        print(f"Next step: commit approved correction via:")
        print(f"  python3 okf_memory/cli.py --store {args.store} commit-supersede --proposal {args.proposal} --actor <agent_name>")

    elif args.command == "commit-supersede":
        from okf_memory.models import Proposal
        if not args.proposal.is_file():
            print(f"Error: Proposal file not found at {args.proposal}", file=sys.stderr)
            sys.exit(1)

        data = json.loads(args.proposal.read_text(encoding="utf-8"))
        prop = Proposal.from_dict(data)

        try:
            new_card, old_card = engine.commit_supersede(prop, actor=args.actor)
            print("[COMMIT SUCCESSFUL]")
            print(f"Successor Card: {new_card.id} (Status: {new_card.status.value}, Revision: {new_card.revision})")
            print(f"  Summary: {new_card.summary}")
            print(f"Target Card: {old_card.id} (Status: {old_card.status.value}, Superseded By: {old_card.superseded_by}, Revision: {old_card.revision})")
            print(f"Actor: {args.actor}")
            print(f"Digest verified: {prop.approved_digest}")
            if prop.approval_record:
                print(f"Approval Audit: Simulated={prop.approval_record.is_simulated} by '{prop.approved_by}' ({prop.approval_record.statement})")
            print(f"Index successfully updated in {args.store / 'index.md'}")
        except Exception as e:
            print(f"[COMMIT FAILED] {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
