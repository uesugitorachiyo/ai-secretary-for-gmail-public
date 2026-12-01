"""Test suite for reliable Drive pending card resolution lifecycle, provenance, and recovery.

Validates that:
1. Resolving a pending correction transitions its Google Drive card from 'pending_resolution'
   to 'resolved' (CardStatus.RESOLVED) in the active snapshot.
2. Pre-resolution bytes of the pending card are preserved in an immutable history archive on Drive
   (history-<pending_card_id>-r1-<hash>.md) with readback verification.
3. Event log for the pending card records action 'resolved' with full provenance (resolved_to,
   resolved_target, actor, tx_id, claim_id, digest).
4. Drive pending card head markdown includes '### Resolution Status & Provenance' section.
5. Active recall excludes both superseded predecessor and resolved pending card, recalling only
   the active successor.
6. read_card_history on the resolved pending card verifies Head at rev 2 (resolved) and rev 1
   (pending_resolution) matched from history archive.
7. Idempotent resolution retries return ALREADY_RESOLVED_IDEMPOTENT without mutating storage.
8. Interrupted resolution recovery verifies Drive commit and pending card resolution before
   finalizing local receipt without unsafe retries.
9. Interrupted claims where transaction did not commit fail closed, preserving 'pending_resolution'
   without false resolved states.
10. Conservative handling of older records gracefully discovers and updates Drive pending cards,
    while records without Drive cards resolve cleanly without inventing fake files.
11. External tampering on pending card is detected before writes and fails closed.
"""

import hashlib
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from functools import partial
from pathlib import Path

from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.mailbox import FictionalMailbox, FictionalEmailMessage
from okf_memory.models import (
    CardStatus,
    ClaimStatus,
    ExternalEditDetectedError,
    MemoryCard,
    PendingCorrectionRecord,
    PendingDecisionClaim,
    PendingStatus,
    Proposal,
    ResolutionReceipt,
    SourceRef,
    StorageInconsistentError,
)
from okf_memory.secretary import AISecretary


class TestPendingResolutionDriveLifecycle(unittest.TestCase):
    """Test suite verifying Google Drive pending card resolution lifecycle and invariants."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="okf-drive-lifecycle-")
        self.state_dir = Path(self.temp_dir) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.adapter = MockDriveAdapter()
        self.drive_folder_name = "Test-OKF-Memory"
        self.authority = SingleMacDriveAuthority(
            adapter=self.adapter,
            drive_folder_name=self.drive_folder_name,
            local_state_dir=self.state_dir,
        )
        self.secretary = AISecretary(authority=self.authority)
        self.ref_time = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
        # Keep the historical fixture dates inside the mailbox lookback.
        self.secretary.ingest_mailbox = partial(
            self.secretary.ingest_mailbox, reference_time=self.ref_time
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_msg(self, msg_id: str, thread_id: str, subject: str, body: str, days_ago: int = 1) -> FictionalEmailMessage:
        return FictionalEmailMessage(
            message_id=msg_id,
            thread_id=thread_id,
            sender="alice@retail.test",
            recipient="user@mybiz.test",
            subject=subject,
            date=(self.ref_time - timedelta(days=days_ago)).isoformat(),
            body=body,
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id=thread_id,
        )

    def test_drive_pending_card_transitions_to_resolved_with_provenance(self):
        """Resolving pending correction transitions its Drive card to 'resolved', archives history, and updates recall."""
        # 1. Ingest initial contract message -> creates okf-0001 (ACTIVE, rev 1)
        msg1 = self._make_msg("msg-init-001", "th-100", "Contract Terms", "Agreed monthly retainer is $4,500.")
        res1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = res1["created_cards"][0]["card_id"]
        self.assertEqual(cid1, "okf-0001")

        # 2. Ingest ambiguous correction -> creates okf-0002 (PENDING_RESOLUTION, rev 1)
        msg2 = self._make_msg("msg-corr-002", "th-100", "Re: Contract Terms", "Correction: retainer is updated to $5,200/month.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]
        p_card_id = res2["created_cards"][0]["card_id"]
        self.assertEqual(p_card_id, "okf-0002")

        # Verify Drive state before resolution
        snap_pre = self.authority.get_active_snapshot()
        self.assertEqual(snap_pre["cards"]["okf-0001"]["status"], CardStatus.ACTIVE.value)
        self.assertEqual(snap_pre["cards"]["okf-0002"]["status"], CardStatus.PENDING_RESOLUTION.value)
        self.assertEqual(snap_pre["cards"]["okf-0002"]["revision"], 1)

        # 3. Resolve the correction
        caller_prov = {"caller_id": "operations_lead", "session": "ses-99", "channel": "cli"}
        res = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id=cid1,
            expected_revision=1,
            evidence="Board approved rate increase to $5,200",
            caller_provenance=caller_prov,
        )
        self.assertEqual(res["status"], "RESOLVED")
        succ_id = res["successor_card_id"]
        self.assertEqual(succ_id, "okf-0003")

        # 4. Verify Google Drive snapshot reflects 'resolved' status on okf-0002
        snap_post = self.authority.get_active_snapshot()
        self.assertIn("okf-0001", snap_post["cards"])
        self.assertIn("okf-0002", snap_post["cards"])
        self.assertIn("okf-0003", snap_post["cards"])

        # Predecessor okf-0001 is SUPERSEDED
        self.assertEqual(snap_post["cards"]["okf-0001"]["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(snap_post["cards"]["okf-0001"]["revision"], 2)
        self.assertEqual(snap_post["cards"]["okf-0001"]["superseded_by"], succ_id)

        # Pending card okf-0002 is RESOLVED (not pending_resolution!)
        p_entry = snap_post["cards"]["okf-0002"]
        self.assertEqual(p_entry["status"], CardStatus.RESOLVED.value)
        self.assertEqual(p_entry["revision"], 2)
        self.assertEqual(p_entry["superseded_by"], succ_id)
        self.assertEqual(p_entry["resolved_to"], succ_id)
        self.assertEqual(p_entry["resolved_target"], cid1)

        # Successor okf-0003 is ACTIVE
        self.assertEqual(snap_post["cards"]["okf-0003"]["status"], CardStatus.ACTIVE.value)
        self.assertEqual(snap_post["cards"]["okf-0003"]["revision"], 2)
        self.assertEqual(snap_post["cards"]["okf-0003"]["supersedes"], cid1)

        # 5. Verify pending card content on Drive has provenance section
        p_card_read = self.authority.read_card_with_provenance("okf-0002")["card"]
        self.assertEqual(p_card_read["status"], CardStatus.RESOLVED.value)
        self.assertEqual(p_card_read["revision"], 2)
        self.assertIn("resolved_to:okf-0003", p_card_read["tags"])
        self.assertIn("resolved_target:okf-0001", p_card_read["tags"])
        self.assertIn("resolution_status:resolved", p_card_read["tags"])
        self.assertIn("resolved_by:operations_lead", p_card_read["tags"])
        self.assertIn("### Resolution Status & Provenance", p_card_read["body"])
        self.assertIn("Resolved Onto Predecessor:** okf-0001", p_card_read["body"])
        self.assertIn("Successor Card ID:** okf-0003", p_card_read["body"])
        self.assertIn("operations_lead", p_card_read["body"])

        # 6. Verify immutable history archive of okf-0002 exists on Drive
        root_f = self.adapter.find_root_folder(self.drive_folder_name)
        all_drive_files = self.adapter.list_files(parent_id=root_f.file_id)
        p_archives = [f for f in all_drive_files if f.name.startswith("history-okf-0002-r1-")]
        self.assertEqual(len(p_archives), 1)
        p_archive_f = p_archives[0]
        p_archive_content = self.adapter.get_file_content(p_archive_f.file_id)
        # Archive should contain rev 1 pending_resolution content
        self.assertIn("Status:** pending_resolution", p_archive_content)

        # 7. Verify event log on Drive recorded 'action: resolved'
        p_events_f = self.authority.resolve_drive_file(root_f.file_id, "okf-0002-events.jsonl")
        self.assertIsNotNone(p_events_f)
        p_events_raw = self.adapter.get_file_content(p_events_f.file_id)
        events = [json.loads(line) for line in p_events_raw.splitlines() if line.strip()]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["action"], "create")
        self.assertEqual(events[1]["action"], "resolved")
        self.assertEqual(events[1]["resolved_to"], "okf-0003")
        self.assertEqual(events[1]["resolved_target"], "okf-0001")
        self.assertEqual(events[1]["actor"], "operations_lead")

        # 8. Verify active recall: ONLY okf-0003 is recalled
        recall_res = self.secretary.recall("retainer")
        self.assertEqual(len(recall_res["matches"]), 1)
        self.assertEqual(recall_res["matches"][0]["card_id"], "okf-0003")
        self.assertIn("5,200", recall_res["matches"][0]["summary"])

        # 9. Verify local pending record
        p_rec = self.authority.get_pending_record(p_id)
        self.assertEqual(p_rec.status, PendingStatus.RESOLVED)
        self.assertEqual(p_rec.resolution.pending_card_id, "okf-0002")
        self.assertIsNotNone(p_rec.resolution.pending_archive_hash)
        self.assertIsNotNone(p_rec.resolution.pending_archive_filename)

    def test_read_card_history_on_resolved_pending_card(self):
        """get_card_history on resolved pending card traces rev 2 (resolved) and rev 1 (archive)."""
        msg1 = self._make_msg("msg-init-002", "th-200", "Contract Terms", "Fee $1,000.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-003", "th-200", "Re: Contract Terms", "Correction: fee $2,000.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Updated fee",
            caller_provenance={"actor": "tester"},
        )

        hist = self.secretary.get_card_history("okf-0002")
        self.assertEqual(hist["card_id"], "okf-0002")
        self.assertEqual(hist["current_revision"], 2)
        self.assertEqual(hist["current_status"], CardStatus.RESOLVED.value)
        self.assertEqual(hist["total_revisions"], 2)

        rev_by_num = {r["revision"]: r for r in hist["revisions"]}
        self.assertIn(1, rev_by_num)
        self.assertEqual(rev_by_num[1]["archive_status"], "HASH_MATCHED_ARCHIVE")
        self.assertEqual(rev_by_num[1]["status"], CardStatus.PENDING_RESOLUTION.value)

        self.assertIn(2, rev_by_num)
        self.assertEqual(rev_by_num[2]["archive_status"], "CURRENT_HEAD")
        self.assertEqual(rev_by_num[2]["status"], CardStatus.RESOLVED.value)

    def test_idempotent_resolution_retry_preserves_drive_and_local_state(self):
        """Repeated resolution call returns ALREADY_RESOLVED_IDEMPOTENT without mutating Drive."""
        msg1 = self._make_msg("msg-init-003", "th-300", "Terms", "Fee $100.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-004", "th-300", "Correction", "Fee $200.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        caller_prov = {"actor": "admin", "session": "s-1"}
        res1 = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Approved",
            caller_provenance=caller_prov,
        )
        self.assertEqual(res1["status"], "RESOLVED")

        snap1 = self.authority.get_active_snapshot()
        root_f = self.adapter.find_root_folder(self.drive_folder_name)
        files_pre = len(self.adapter.list_files(parent_id=root_f.file_id))

        # Idempotent retry
        res_idem = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Approved",
            caller_provenance=caller_prov,
        )
        self.assertEqual(res_idem["status"], "ALREADY_RESOLVED_IDEMPOTENT")
        self.assertEqual(res_idem["predecessor_card_id"], "okf-0001")
        self.assertEqual(res_idem["successor_card_id"], res1["successor_card_id"])

        # Drive sequence and file count unchanged
        snap2 = self.authority.get_active_snapshot()
        self.assertEqual(snap1["sequence"], snap2["sequence"])
        self.assertEqual(snap1["digest"], snap2["digest"])
        files_post = len(self.adapter.list_files(parent_id=root_f.file_id))
        self.assertEqual(files_pre, files_post)

    def test_interrupted_resolution_recovery_after_transaction_commit(self):
        """When process crashes after Drive transaction commits before saving local receipt, recovery finalizes cleanly."""
        msg1 = self._make_msg("msg-init-004", "th-400", "Terms", "Rate $10.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-005", "th-400", "Correction", "Rate $20.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        caller_prov = {"actor": "admin"}
        evidence = "Approved rate update"
        evidence_hash = hashlib.sha256(evidence.strip().encode("utf-8")).hexdigest()
        prov_hash = hashlib.sha256(json.dumps(caller_prov, sort_keys=True).encode("utf-8")).hexdigest()

        # Execute transaction directly to simulate commit
        succ_id = "okf-0003"
        claim_id = "claim-crash-001"
        claim = PendingDecisionClaim(
            claim_id=claim_id,
            request_id="req-crash-001",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id=succ_id,
            evidence=evidence,
            evidence_hash=evidence_hash,
            caller_provenance=caller_prov,
            caller_provenance_hash=prov_hash,
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        # Set local pending record to have active_claim_id
        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = claim_id
        self.authority.save_pending_record(prec)

        # Execute the transaction under authority (simulating successful Drive commit)
        succ_card = MemoryCard(
            id=succ_id,
            title="Contract Renewal",
            summary="Rate $20",
            tags=["thread:th-400", "resolved_pending:" + p_id, "secretary"],
            status=CardStatus.ACTIVE,
            decision="Updated rate $20",
            reason=f"Resolved pending correction {p_id} by admin [claim:{claim_id}:{claim.claim_digest}]: {evidence}",
            source_refs=prec.source_refs,
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown=f"Updated rate $20 [claim:{claim_id}:{claim.claim_digest}]",
        )
        prop = Proposal(
            proposal_id="prop-res-crash-001",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance=caller_prov, statement="Test approve")
        self.authority.execute_transaction(prop, actor="admin")

        # Now restart a fresh authority and secretary instance (simulating post-crash restart)
        fresh_authority = SingleMacDriveAuthority(
            adapter=self.adapter,
            drive_folder_name=self.drive_folder_name,
            local_state_dir=self.state_dir,
        )
        fresh_secretary = AISecretary(authority=fresh_authority)

        # Call resolve_pending_correction on the restarted instance with same parameters
        rec_res = fresh_secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence=evidence,
            caller_provenance=caller_prov,
            request_id="req-crash-001",
        )
        self.assertEqual(rec_res["status"], "RECOVERED_COMMITTED_DECISION")
        self.assertEqual(rec_res["successor_card_id"], succ_id)
        self.assertEqual(rec_res["predecessor_card_id"], "okf-0001")

        # Verify local record is now RESOLVED
        final_prec = fresh_authority.get_pending_record(p_id)
        self.assertEqual(final_prec.status, PendingStatus.RESOLVED)
        self.assertEqual(final_prec.resolution.successor_card_id, succ_id)

    def test_interrupted_resolution_before_commit_fails_closed(self):
        """When process crashes before transaction commits, restart fails closed without false resolved states."""
        msg1 = self._make_msg("msg-init-005", "th-500", "Terms", "Rate $100.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-006", "th-500", "Correction", "Rate $200.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        caller_prov = {"actor": "admin"}
        evidence = "Rate amendment"
        ev_hash = hashlib.sha256(evidence.encode("utf-8")).hexdigest()
        pr_hash = hashlib.sha256(json.dumps(caller_prov, sort_keys=True).encode("utf-8")).hexdigest()

        # Simulate claim saved, but transaction NEVER executed before crash
        claim = PendingDecisionClaim(
            claim_id="claim-uncommitted-01",
            request_id="req-uncommitted-01",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id="okf-0003",
            evidence=evidence,
            evidence_hash=ev_hash,
            caller_provenance=caller_prov,
            caller_provenance_hash=pr_hash,
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        self.authority.save_decision_claim(claim)
        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = "claim-uncommitted-01"
        self.authority.save_pending_record(prec)

        # Fresh instance on restart
        fresh_authority = SingleMacDriveAuthority(
            adapter=self.adapter,
            drive_folder_name=self.drive_folder_name,
            local_state_dir=self.state_dir,
        )
        fresh_secretary = AISecretary(authority=fresh_authority)

        # Calling resolve MUST FAIL CLOSED with StorageInconsistentError
        with self.assertRaises(StorageInconsistentError) as ctx:
            fresh_secretary.resolve_pending_correction(
                pending_id=p_id,
                target_card_id="okf-0001",
                expected_revision=1,
                evidence=evidence,
                caller_provenance=caller_prov,
                request_id="req-uncommitted-01",
            )
        self.assertIn("Automatic unsafe retry is prohibited", str(ctx.exception))

        # Invariant: Drive pending card okf-0002 remains 'pending_resolution', NOT 'resolved'
        snap = fresh_authority.get_active_snapshot()
        self.assertEqual(snap["cards"]["okf-0002"]["status"], CardStatus.PENDING_RESOLUTION.value)
        self.assertEqual(snap["cards"]["okf-0001"]["status"], CardStatus.ACTIVE.value)

    def test_conservative_handling_of_old_record_without_pending_card_id(self):
        """An old pending record where pending_card_id is None discovers matching card on Drive and resolves it."""
        msg1 = self._make_msg("msg-init-006", "th-600", "Terms", "Rate $500.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-007", "th-600", "Correction", "Rate $600.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Simulate older format: wipe pending_card_id from local record
        prec = self.authority.get_pending_record(p_id)
        prec.pending_card_id = None
        self.authority.save_pending_record(prec)
        self.assertIsNone(self.authority.get_pending_record(p_id).pending_card_id)

        # Resolve pending correction
        res = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Owner confirmed amendment",
            caller_provenance={"actor": "ops"},
        )
        self.assertEqual(res["status"], "RESOLVED")

        # Drive card okf-0002 was discovered and transitioned to 'resolved'
        snap = self.authority.get_active_snapshot()
        self.assertEqual(snap["cards"]["okf-0002"]["status"], CardStatus.RESOLVED.value)
        self.assertEqual(snap["cards"]["okf-0002"]["revision"], 2)

    def test_conservative_handling_of_old_record_with_no_drive_card(self):
        """A purely local pending record without a Drive card resolves cleanly onto predecessor without fake files."""
        # Create initial card on Drive
        msg1 = self._make_msg("msg-init-007", "th-700", "Terms", "Rate $700.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))

        # Synthesize a purely local pending record with no Drive card
        p_id = "pend-local-only-99"
        prec = PendingCorrectionRecord(
            pending_id=p_id,
            message_id="msg-synth-001",
            thread_id="th-700",
            date=self.ref_time.isoformat(),
            sender="alice@retail.test",
            subject="Local amendment",
            extracted_summary="Adjusted rate",
            source_refs=[SourceRef(ref_id="msg-synth-001", source_type="email_header")],
            candidate_card_ids=["okf-0001"],
            status=PendingStatus.PENDING,
            pending_card_id=None,
        )
        self.authority.save_pending_record(prec)

        # Resolve the purely local correction
        res = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Local evidence",
            caller_provenance={"actor": "local"},
        )
        self.assertEqual(res["status"], "RESOLVED")
        succ_id = res["successor_card_id"]

        # Predecessor okf-0001 is superseded by okf-0002
        snap = self.authority.get_active_snapshot()
        self.assertEqual(snap["cards"]["okf-0001"]["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(snap["cards"][succ_id]["status"], CardStatus.ACTIVE.value)

    def test_external_tamper_on_pending_card_fails_closed_before_resolution(self):
        """Tampering with pending card content on Drive triggers ExternalEditDetectedError before resolution."""
        msg1 = self._make_msg("msg-init-008", "th-800", "Terms", "Rate $800.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-008", "th-800", "Correction", "Rate $850.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Tamper with okf-0002.md on Drive
        root_f = self.adapter.find_root_folder(self.drive_folder_name)
        p_file = self.authority.resolve_drive_file(root_f.file_id, "okf-0002.md")
        self.adapter.update_file(p_file.file_id, "TAMPERED OUT-OF-BAND CONTENT")

        # Resolving MUST FAIL CLOSED with StorageInconsistentError wrapping ExternalEditDetectedError
        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.resolve_pending_correction(
                pending_id=p_id,
                target_card_id="okf-0001",
                expected_revision=1,
                evidence="Owner approved",
                caller_provenance={"actor": "ops"},
            )
        self.assertIsInstance(ctx.exception.__cause__, ExternalEditDetectedError)

        # Invariant: okf-0001 was NOT superseded; no transaction committed
        snap = self.authority.get_active_snapshot()
        self.assertEqual(snap["cards"]["okf-0001"]["status"], CardStatus.ACTIVE.value)

    def test_reject_resolving_with_conflicting_target_or_stale_revision(self):
        """Resolving pending correction rejects invalid candidates or stale revisions."""
        msg1 = self._make_msg("msg-init-009", "th-900", "Terms", "Rate $900.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-009", "th-900", "Correction", "Rate $950.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # 1. Invalid target card not in candidates
        with self.assertRaises(ValueError) as ctx:
            self.secretary.resolve_pending_correction(
                pending_id=p_id,
                target_card_id="okf-9999",
                expected_revision=1,
                evidence="Approved",
                caller_provenance={"actor": "ops"},
            )
        self.assertIn("not among candidate cards", str(ctx.exception))

        # 2. Stale expected revision (expected 2, live is 1)
        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.resolve_pending_correction(
                pending_id=p_id,
                target_card_id="okf-0001",
                expected_revision=2,
                evidence="Approved",
                caller_provenance={"actor": "ops"},
            )
        self.assertIn("Stale revision conflict", str(ctx.exception))

    def test_list_pending_corrections_reconciliation_after_committed_tx_before_receipt_then_retry(self):
        """When list_pending_corrections runs after transaction commit but before receipt write, it reconciles cleanly."""
        msg1 = self._make_msg("msg-init-010", "th-1000", "Terms", "Fee $1,000.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-010", "th-1000", "Correction", "Fee $1,500.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        caller_prov = {"actor": "finance_lead", "session": "s-100"}
        evidence = "Board approved $1,500 fee"
        ev_hash = hashlib.sha256(evidence.strip().encode("utf-8")).hexdigest()
        pr_hash = hashlib.sha256(json.dumps(caller_prov, sort_keys=True).encode("utf-8")).hexdigest()

        # Step A: Setup protected decision claim bound to successor okf-0003
        claim_id = "claim-list-recov-01"
        succ_id = "okf-0003"
        claim = PendingDecisionClaim(
            claim_id=claim_id,
            request_id="req-list-01",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id=succ_id,
            evidence=evidence,
            evidence_hash=ev_hash,
            caller_provenance=caller_prov,
            caller_provenance_hash=pr_hash,
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = claim_id
        prec.pending_card_id = "okf-0002"
        self.authority.save_pending_record(prec)

        # Step B: Execute Drive transaction (simulate crash right after Drive transaction commits)
        succ_card = MemoryCard(
            id=succ_id,
            title="Contract Terms",
            summary="Fee $1,500",
            tags=["thread:th-1000", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Fee $1,500",
            reason=f"Resolved pending {p_id} by finance_lead [claim:{claim_id}:{claim.claim_digest}]: {evidence}",
            source_refs=prec.source_refs,
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown=f"Fee $1,500 [claim:{claim_id}:{claim.claim_digest}]",
        )
        prop = Proposal(
            proposal_id="prop-list-recov-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance=caller_prov, statement="Finance approved")
        self.authority.execute_transaction(prop, actor="finance_lead")

        # Step C: list_pending_corrections runs (e.g. user checks review queue)
        pending_list = self.secretary.list_pending_corrections(status="pending")
        self.assertEqual(len(pending_list), 0)

        resolved_list = self.secretary.list_pending_corrections(status="resolved")
        self.assertEqual(len(resolved_list), 1)
        r_item = resolved_list[0]
        self.assertEqual(r_item["pending_id"], p_id)
        self.assertEqual(r_item["status"], "resolved")
        self.assertIsNotNone(r_item["resolution"])
        self.assertEqual(r_item["resolution"]["successor_card_id"], succ_id)
        self.assertEqual(r_item["resolution"]["target_card_id"], "okf-0001")

        # Step D: Caller retries resolve_pending_correction with matching parameters
        res_retry = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence=evidence,
            caller_provenance=caller_prov,
            request_id="req-list-01",
        )
        self.assertEqual(res_retry["status"], "ALREADY_RESOLVED_IDEMPOTENT")
        self.assertEqual(res_retry["predecessor_card_id"], "okf-0001")
        self.assertEqual(res_retry["successor_card_id"], succ_id)
        self.assertEqual(res_retry["receipt"]["claim_id"], claim_id)

    def test_ingest_reconciliation_after_committed_tx_before_receipt_then_retry(self):
        """When ingest_mailbox runs after transaction commit but before receipt write, it reconciles cleanly."""
        msg1 = self._make_msg("msg-init-011", "th-1100", "Terms", "Rate $110.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-011", "th-1100", "Correction", "Rate $120.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        caller_prov = {"actor": "admin"}
        evidence = "Rate amendment $120"
        ev_hash = hashlib.sha256(evidence.strip().encode("utf-8")).hexdigest()
        pr_hash = hashlib.sha256(json.dumps(caller_prov, sort_keys=True).encode("utf-8")).hexdigest()

        claim_id = "claim-ingest-recov-01"
        succ_id = "okf-0003"
        claim = PendingDecisionClaim(
            claim_id=claim_id,
            request_id="req-ingest-01",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id=succ_id,
            evidence=evidence,
            evidence_hash=ev_hash,
            caller_provenance=caller_prov,
            caller_provenance_hash=pr_hash,
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = claim_id
        prec.pending_card_id = "okf-0002"
        self.authority.save_pending_record(prec)

        # Execute Drive transaction
        succ_card = MemoryCard(
            id=succ_id,
            title="Terms",
            summary="Rate $120",
            tags=["thread:th-1100", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Rate $120",
            reason=f"Resolved pending {p_id} [claim:{claim_id}:{claim.claim_digest}]: {evidence}",
            source_refs=prec.source_refs,
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown=f"Rate $120 [claim:{claim_id}:{claim.claim_digest}]",
        )
        prop = Proposal(
            proposal_id="prop-ingest-recov-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance=caller_prov, statement="Admin approve")
        self.authority.execute_transaction(prop, actor="admin")

        # Ingest an unrelated message into mailbox (triggers reconciliation)
        msg_unrelated = self._make_msg("msg-unrelated-099", "th-9999", "Office Supplies", "Purchased paper towels.")
        ing_res = self.secretary.ingest_mailbox(FictionalMailbox([msg_unrelated]))
        self.assertEqual(len(ing_res["created_cards"]), 1)

        # Verify record in local registry was safely reconciled to RESOLVED with receipt
        prec_post = self.authority.get_pending_record(p_id)
        self.assertEqual(prec_post.status, PendingStatus.RESOLVED)
        self.assertIsNotNone(prec_post.resolution)
        self.assertEqual(prec_post.resolution.successor_card_id, succ_id)

        # Subsequent resolve retry succeeds idempotently
        res_retry = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence=evidence,
            caller_provenance=caller_prov,
            request_id="req-ingest-01",
        )
        self.assertEqual(res_retry["status"], "ALREADY_RESOLVED_IDEMPOTENT")

    def test_reconciliation_fails_closed_when_claim_missing_for_resolved_drive_card(self):
        """When Drive pending card is resolved but no local decision claim exists, reconciliation FAILS CLOSED."""
        msg1 = self._make_msg("msg-init-012", "th-1200", "Terms", "Rate $1200.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-012", "th-1200", "Correction", "Rate $1250.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Directly execute supersede transaction on Drive without saving any local claim
        succ_card = MemoryCard(
            id="okf-0003",
            title="Terms",
            summary="Rate $1250",
            tags=["thread:th-1200", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Rate $1250",
            reason=f"Resolved pending {p_id}",
            source_refs=[],
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown="Rate $1250",
        )
        prop = Proposal(
            proposal_id="prop-no-claim-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance={"actor": "unknown"}, statement="Approve")
        self.authority.execute_transaction(prop, actor="unknown")

        # Reconciliation MUST FAIL CLOSED because no durable claim exists to verify provenance
        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.list_pending_corrections()
        self.assertIn("no matching decision claim exists", str(ctx.exception))

    def test_reconciliation_fails_closed_on_mismatched_claim_successor(self):
        """When claim's expected successor mismatches the actual Drive supersede successor, reconciliation FAILS CLOSED."""
        msg1 = self._make_msg("msg-init-013", "th-1300", "Terms", "Rate $1300.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-013", "th-1300", "Correction", "Rate $1350.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Claim binds to okf-0099
        claim = PendingDecisionClaim(
            claim_id="claim-mismatch-succ-01",
            request_id="req-mismatch-succ-01",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id="okf-0099",
            evidence="Evidence",
            evidence_hash=hashlib.sha256(b"Evidence").hexdigest(),
            caller_provenance={"actor": "ops"},
            caller_provenance_hash=hashlib.sha256(b'{"actor": "ops"}').hexdigest(),
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = "claim-mismatch-succ-01"
        prec.pending_card_id = "okf-0002"
        self.authority.save_pending_record(prec)

        # Drive transaction created okf-0003 instead of okf-0099
        succ_card = MemoryCard(
            id="okf-0003",
            title="Terms",
            summary="Rate $1350",
            tags=["thread:th-1300", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Rate $1350",
            reason=f"Resolved [claim:claim-mismatch-succ-01:{claim.claim_digest}]",
            source_refs=[],
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown=f"Body [claim:claim-mismatch-succ-01:{claim.claim_digest}]",
        )
        prop = Proposal(
            proposal_id="prop-mismatch-succ-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance={"actor": "ops"}, statement="Approve")
        self.authority.execute_transaction(prop, actor="ops")

        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.list_pending_corrections()
        self.assertIn("Mismatched successor", str(ctx.exception))

    def test_reconciliation_fails_closed_on_mismatched_claim_target(self):
        """When claim's target predecessor mismatches the actual superseded card, reconciliation FAILS CLOSED."""
        msg1 = self._make_msg("msg-init-014", "th-1400", "Terms", "Rate $1400.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-014", "th-1400", "Correction", "Rate $1450.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Claim claims target okf-0099
        claim = PendingDecisionClaim(
            claim_id="claim-mismatch-target-01",
            request_id="req-mismatch-target-01",
            pending_id=p_id,
            target_card_id="okf-0099",
            expected_revision=1,
            expected_successor_card_id="okf-0003",
            evidence="Evidence",
            evidence_hash=hashlib.sha256(b"Evidence").hexdigest(),
            caller_provenance={"actor": "ops"},
            caller_provenance_hash=hashlib.sha256(b'{"actor": "ops"}').hexdigest(),
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = "claim-mismatch-target-01"
        prec.pending_card_id = "okf-0002"
        self.authority.save_pending_record(prec)

        # Drive transaction superseded okf-0001
        succ_card = MemoryCard(
            id="okf-0003",
            title="Terms",
            summary="Rate $1450",
            tags=["thread:th-1400", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Rate $1450",
            reason=f"Resolved [claim:claim-mismatch-target-01:{claim.claim_digest}]",
            source_refs=[],
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown=f"Body [claim:claim-mismatch-target-01:{claim.claim_digest}]",
        )
        prop = Proposal(
            proposal_id="prop-mismatch-target-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance={"actor": "ops"}, statement="Approve")
        self.authority.execute_transaction(prop, actor="ops")

        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.list_pending_corrections()
        self.assertIn("Target card 'okf-0099' bound to claim not found in storage snapshot", str(ctx.exception))

    def test_reconciliation_fails_closed_on_missing_claim_marker_in_successor(self):
        """When successor card does not contain expected claim marker, reconciliation FAILS CLOSED."""
        msg1 = self._make_msg("msg-init-015", "th-1500", "Terms", "Rate $1500.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        msg2 = self._make_msg("msg-corr-015", "th-1500", "Correction", "Rate $1550.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        p_id = res2["pending_corrections"][0]["pending_id"]

        claim = PendingDecisionClaim(
            claim_id="claim-missing-marker-01",
            request_id="req-missing-marker-01",
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            expected_successor_card_id="okf-0003",
            evidence="Evidence",
            evidence_hash=hashlib.sha256(b"Evidence").hexdigest(),
            caller_provenance={"actor": "ops"},
            caller_provenance_hash=hashlib.sha256(b'{"actor": "ops"}').hexdigest(),
            claimed_at=datetime.now(timezone.utc).isoformat(),
            status=ClaimStatus.CLAIMED,
        )
        claim.claim_digest = claim.compute_digest()
        self.authority.save_decision_claim(claim)

        prec = self.authority.get_pending_record(p_id)
        prec.active_claim_id = "claim-missing-marker-01"
        prec.pending_card_id = "okf-0002"
        self.authority.save_pending_record(prec)

        # Drive successor card does NOT contain claim marker in body or reason
        succ_card = MemoryCard(
            id="okf-0003",
            title="Terms",
            summary="Rate $1550",
            tags=["thread:th-1500", f"resolved_pending:{p_id}", "secretary"],
            status=CardStatus.ACTIVE,
            decision="Rate $1550",
            reason=f"Resolved without marker",
            source_refs=[],
            created_at=self.ref_time.isoformat(),
            updated_at=self.ref_time.isoformat(),
            revision=2,
            supersedes="okf-0001",
            body_markdown="Unmarked body content",
        )
        prop = Proposal(
            proposal_id="prop-missing-marker-01",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=succ_card,
            expected_revision=1,
            pending_card_id="okf-0002",
            reason=f"Resolved pending {p_id}",
        )
        prop.approve_as_local_resolution(caller_provenance={"actor": "ops"}, statement="Approve")
        self.authority.execute_transaction(prop, actor="ops")

        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.list_pending_corrections()
        self.assertIn("does not contain expected claim marker", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
