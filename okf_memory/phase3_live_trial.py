"""Phase 3 Bounded Live Google Drive Verification Trial.

Executes end-to-end verified state transitions against Google Drive in the
authorized dedicated app-owned test folder using the isolated desktop client GWS config.

Safety & Disclosures:
- Restricted to parent folder fictional-folder-not-configured (okf-phase2-test-0e1758feeaa9).
- Runs within an isolated subfolder to guarantee starting cleanliness.
- Uses isolated GWS configuration only (no default/production credentials).
- Strictly uses fictional business records (Project Aurora, Nov 13 -> Nov 16).
- Mutual exclusion is enforced locally on macOS by SingleMacDriveAuthority (fcntl.flock).
- External out-of-band concurrency limitation is explicitly documented.
- Zero emission of tokens, secrets, or account identities.
"""

import os
import sys
import json
import uuid
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, timezone

# Ensure package import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    Proposal,
    ExternalEditDetectedError,
    StorageInconsistentError,
)
from okf_memory.drive_adapter import BoundedGWSDriveAdapter
from okf_memory.authority import SingleMacDriveAuthority


PARENT_DEDICATED_FOLDER_ID = "fictional-folder-not-configured"
ISOLATED_CONFIG_DIR = "./.local-only-not-configured"


def run_phase3_live_trial() -> dict:
    raise StorageInconsistentError(
        "Legacy Phase 3 live runner is disabled: its direct mutation path lacks independent account and scope validation."
    )
    results = {
        "status": "RUNNING",
        "parent_folder_id": PARENT_DEDICATED_FOLDER_ID,
        "config_dir": ISOLATED_CONFIG_DIR,
        "steps": {},
        "file_ids": {},
        "snapshots": {},
        "disclosures": [
            "Single-Mac fcntl.flock advisory lock coordinates only local cooperating processes sharing the same local_state_dir.",
            "External concurrent writes to Drive during open transaction windows are uncoordinated over GWS CLI 0.22.5.",
            "Simulated approvals are unkeyed test artifacts demonstrating tamper detection and do not constitute actual human authorization.",
            "Production/general-use APIs remain hard-disabled; only drive.file in dedicated folder is exercised.",
        ],
    }

    print("=== Step 1: Initializing BoundedGWSDriveAdapter and verifying connection ===")
    base_adapter = BoundedGWSDriveAdapter(
        dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
        config_dir=ISOLATED_CONFIG_DIR,
        keyring_backend="file",
    )
    conn = base_adapter.check_connection()
    if not conn.is_connected:
        raise RuntimeError(f"Connection check failed: {conn.diagnostic_message}")
    print(f"  Connection successful: auth_method={conn.auth_method}, scopes={len(conn.granted_scopes)}")
    results["steps"]["connection_check"] = {
        "is_connected": conn.is_connected,
        "auth_method": conn.auth_method,
        "scopes": conn.granted_scopes,
    }

    # Step 2: Create a dedicated trial subfolder inside PARENT_DEDICATED_FOLDER_ID
    trial_subfolder_name = f"phase3-trial-{uuid.uuid4().hex[:8]}"
    print(f"\n=== Step 2: Creating clean trial subfolder '{trial_subfolder_name}' ===")
    trial_adapter = base_adapter.create_subfolder(trial_subfolder_name)
    trial_folder_id = trial_adapter.dedicated_folder_id
    print(f"  Subfolder created: ID={trial_folder_id}")
    results["trial_subfolder"] = {
        "name": trial_subfolder_name,
        "file_id": trial_folder_id,
    }

    # Step 3: Initialize local authority state directory
    local_state_dir = Path(__file__).resolve().parent.parent / f".phase3-authority-state-{trial_subfolder_name}"
    local_state_dir.mkdir(parents=True, exist_ok=True)
    try:
        authority = SingleMacDriveAuthority(
            local_state_dir=local_state_dir,
            adapter=trial_adapter,
            drive_folder_name=trial_subfolder_name,
        )
        print(f"  SingleMacDriveAuthority initialized at {local_state_dir}")

        # Step 4: Transaction 1 - Create initial card (okf-0001, Friday 2026-11-13)
        print("\n=== Step 3: Executing Transaction 1 (Create okf-0001: Friday 2026-11-13) ===")
        card1 = MemoryCard(
            id="okf-0001",
            title="Project Aurora Milestone Deadline",
            summary="Final design deliverables milestone is scheduled for Friday 2026-11-13 at 17:00 UTC.",
            tags=["project-aurora", "milestone", "deadline"],
            status=CardStatus.ACTIVE,
            decision="Establish authoritative baseline milestone for Project Aurora.",
            reason="Project kickoff coordination requirements.",
            source_refs=[
                SourceRef(
                    ref_id="src-email-header-01",
                    source_type="fictional_email_header",
                    date="2026-11-10",
                    origin="engineering-lead",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Header Date: 2026-11-10; Subject: Project Aurora Baseline",
                )
            ],
            created_at="2026-11-10T12:00:00Z",
            updated_at="2026-11-10T12:00:00Z",
        )
        prop1 = Proposal(
            proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Initial milestone record creation for Project Aurora.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)
        tx1_res = authority.execute_transaction(prop1, actor="antigravity_agent")
        print(f"  Transaction 1 committed: tx_id={tx1_res['tx_id']}, sequence={tx1_res['sequence']}")
        print(f"  Snapshot digest: {tx1_res['snapshot_digest']}")
        results["steps"]["tx1_create"] = tx1_res

        # Step 5: Read back card 1 with provenance directly from Drive
        print("\n=== Step 4: Provenance Readback of okf-0001 ===")
        read1 = authority.read_card_with_provenance("okf-0001")
        print(f"  Card ID: {read1['card']['id']}, Status: {read1['status']}, Revision: {read1['card']['revision']}")
        print(f"  Predecessor Link: {read1['predecessor_link_state']}")
        print(f"  Snapshot Seq: {read1['snapshot_sequence']}, Digest: {read1['snapshot_digest'][:24]}...")
        results["steps"]["read1"] = {
            "card_id": read1["card"]["id"],
            "status": read1["status"],
            "revision": read1["card"]["revision"],
            "predecessor_link_state": read1["predecessor_link_state"],
            "snapshot_sequence": read1["snapshot_sequence"],
        }

        # Step 6: Transaction 2 - Supersede okf-0001 with okf-0002 (Monday 2026-11-16)
        print("\n=== Step 5: Executing Transaction 2 (Supersede okf-0001 -> okf-0002: Monday 2026-11-16) ===")
        card2 = MemoryCard(
            id="okf-0002",
            title="Project Aurora Milestone Deadline (Rescheduled)",
            summary="Final design deliverables milestone is rescheduled to Monday 2026-11-16 at 17:00 UTC.",
            tags=["project-aurora", "milestone", "deadline"],
            status=CardStatus.ACTIVE,
            decision="Reschedule delivery deadline to Monday 2026-11-16 per executive review.",
            reason="Executive committee request for extended QA review period.",
            source_refs=[
                SourceRef(
                    ref_id="src-coordination-call-02",
                    source_type="fictional_calendar_invite",
                    date="2026-11-10",
                    origin="program-manager",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Invite Date: 2026-11-10; Title: Aurora Schedule Alignment",
                )
            ],
            created_at="2026-11-10T16:00:00Z",
            updated_at="2026-11-10T16:00:00Z",
            supersedes="okf-0001",
        )
        prop2 = Proposal(
            proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=card2,
            expected_revision=1,
            reason="Reschedule Project Aurora milestone from Friday to Monday per executive alignment.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)
        tx2_res = authority.execute_transaction(prop2, actor="antigravity_agent")
        print(f"  Transaction 2 committed: tx_id={tx2_res['tx_id']}, sequence={tx2_res['sequence']}")
        print(f"  Snapshot digest: {tx2_res['snapshot_digest']}")
        results["steps"]["tx2_supersede"] = tx2_res

        # Step 7: Provenance readback of both cards from Drive
        print("\n=== Step 6: Provenance Readback of okf-0002 and okf-0001 ===")
        read2 = authority.read_card_with_provenance("okf-0002")
        print(f"  [Active] okf-0002: Status={read2['status']}, Rev={read2['card']['revision']}")
        print(f"           Predecessor link: {read2['predecessor_link_state']} (Card: {read2['predecessor_card']['id']})")
        print(f"           Disclaimer: {read2['unknown_successor_disclaimer'][:60]}...")

        read1_post = authority.read_card_with_provenance("okf-0001")
        print(f"  [Superseded] okf-0001: Status={read1_post['status']}, Rev={read1_post['card']['revision']}")
        print(f"               Successor link: {read1_post['successor_link_state']} (Card: {read1_post['successor_card']['id']})")
        print(f"               Predecessor body preserved: {len(read1_post['card'].get('body', ''))} chars")

        results["steps"]["read2"] = {
            "card_id": read2["card"]["id"],
            "status": read2["status"],
            "revision": read2["card"]["revision"],
            "predecessor_link_state": read2["predecessor_link_state"],
            "predecessor_card_id": read2["predecessor_card"]["id"] if read2.get("predecessor_card") else None,
            "snapshot_sequence": read2["snapshot_sequence"],
        }
        results["steps"]["read1_post"] = {
            "card_id": read1_post["card"]["id"],
            "status": read1_post["status"],
            "revision": read1_post["card"]["revision"],
            "successor_link_state": read1_post["successor_link_state"],
            "successor_card_id": read1_post["successor_card"]["id"] if read1_post.get("successor_card") else None,
            "snapshot_sequence": read1_post["snapshot_sequence"],
        }

        # Step 8: Verify external edit detection on live Drive
        print("\n=== Step 7: Testing Live Drive External Edit Detection ===")
        print("  Injecting unauthorized card file into Drive folder...")
        unauth_f = trial_adapter.create_file("unauthorized-external-card.md", "# Malicious Card Content")
        print(f"  Unauthorized file created: ID={unauth_f.file_id}")
        try:
            authority.detect_external_edits(trial_folder_id)
            raise AssertionError("detect_external_edits failed to catch unauthorized file!")
        except ExternalEditDetectedError as e:
            print(f"  SUCCESS: ExternalEditDetectedError caught as expected: {str(e)[:100]}...")
            results["steps"]["external_edit_detection"] = {
                "detected": True,
                "error": str(e)[:120],
            }
        finally:
            trial_adapter.delete_file(unauth_f.file_id)
            print("  Cleaned up injected unauthorized file.")

        # Re-verify clean detection after cleanup
        clean_check = authority.detect_external_edits(trial_folder_id)
        print(f"  Clean check post-cleanup: {clean_check['clean']}")

        # Step 9: Verify Crash/Interruption Recovery on live Drive
        print("\n=== Step 8: Testing Live Drive Crash Recovery ===")
        # Simulate a crash during staging by creating staged files and leaving a STAGING journal
        crash_tx_id = f"tx-{uuid.uuid4().hex[:8]}"
        staged_intent = {
            "tx_id": crash_tx_id,
            "status": "STAGED",
            "action_type": "create",
            "card_id": "okf-crash-test",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        staged_f = trial_adapter.create_file(f"staged-tx-{crash_tx_id}.json", json.dumps(staged_intent, indent=2), mime_type="application/json")
        staged_c = trial_adapter.create_file(f"staged-{crash_tx_id}-okf-crash-test.md", "# Staged Crash Test")
        
        # Write local journal in STAGING state
        active_snap = authority.get_active_snapshot()
        journal_payload = {
            "tx_id": crash_tx_id,
            "status": "STAGING",
            "parent_sequence": active_snap["sequence"],
            "parent_digest": active_snap["digest"],
            "card_id": "okf-crash-test",
            "predecessor_id": None,
            "expected_files": {f"staged-{crash_tx_id}-okf-crash-test.md": "fakehash"},
            "promoted_files": [],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        authority.journal_file.write_text(json.dumps(journal_payload, indent=2), encoding="utf-8")
        print(f"  Injected interrupted STAGING state for {crash_tx_id}")

        # Now execute a new transaction: authority must recover interrupted journal, write aborted marker, and proceed
        card3 = MemoryCard(
            id="okf-0003",
            title="Project Aurora Quality Review Milestone",
            summary="Quality assurance and verification milestone is scheduled for Wednesday 2026-11-18.",
            tags=["project-aurora", "milestone", "qa"],
            status=CardStatus.ACTIVE,
            decision="Establish QA review checkpoint.",
            reason="Quality verification milestone.",
            source_refs=[],
            created_at="2026-11-10T18:00:00Z",
            updated_at="2026-11-10T18:00:00Z",
        )
        prop3 = Proposal(
            proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
            action_type="create",
            target_card_id=None,
            proposed_card=card3,
            reason="Add QA review milestone.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop3.approve(approver="simulated_reviewer", is_simulated=True)
        tx3_res = authority.execute_transaction(prop3, actor="antigravity_agent")
        print(f"  Recovery & Transaction 3 committed: tx_id={tx3_res['tx_id']}, sequence={tx3_res['sequence']}")
        results["steps"]["tx3_recovery_and_create"] = tx3_res

        # Step 10: List final Drive folder contents and collect file IDs
        print("\n=== Step 9: Final Listing of Dedicated Drive Trial Folder ===")
        all_final_files = trial_adapter.list_files()
        print(f"  Total files in trial folder: {len(all_final_files)}")
        for f in sorted(all_final_files, key=lambda x: x.name):
            print(f"    - {f.name} ({f.file_id}) [{f.mime_type}]")
            results["file_ids"][f.name] = {
                "file_id": f.file_id,
                "mime_type": f.mime_type,
                "size_bytes": f.size_bytes,
            }

        # Collect snapshot state
        final_snap = authority.get_active_snapshot()
        results["snapshots"] = {
            "sequence": final_snap["sequence"],
            "digest": final_snap["digest"],
            "cards": list(final_snap["cards"].keys()),
        }

        results["status"] = "PASSED"
        print("\n=== Phase 3 Bounded Live Google Drive Trial: ALL CHECKS PASSED ===")
        return results

    finally:
        # Keep local_state_dir intact for verification inspection
        pass


if __name__ == "__main__":
    res = run_phase3_live_trial()
    output_path = Path(__file__).resolve().parent.parent / "evidence" / "PHASE3-LIVE-TRIAL-RECEIPT.json"
    output_path.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"\nSaved trial receipt to {output_path}")
