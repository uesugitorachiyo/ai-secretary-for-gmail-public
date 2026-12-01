"""Tests for reproduction, fail-closed pre-save, and unverified recovery semantics
for the pending correction crash window.

Validates:
1. Injected post-commit registry failure: Drive pending card exists in active snapshot,
   but local PendingCorrectionRecord was not written or was lost before restart.
   Demonstrates that without reconciliation, source deduplication suppresses re-ingestion
   while the correction is missing from the review queue.
2. Safe reconciliation without local original: AISecretary detects orphan PENDING_RESOLUTION
   cards on Drive and restores their local record with explicit status RECOVERY_UNVERIFIED.
   Active cards alone are NOT used to infer whether it was resolved or dismissed.
3. Barred from resolution and dismissal: Any record marked RECOVERY_UNVERIFIED is strictly
   prohibited from being resolved or dismissed until a separately designed verified recovery procedure.
4. Durable fail-closed pre-save: During normal ingestion, local PendingCorrectionRecord is
   pre-saved before the Drive transaction commits. An uncertain failure preserves the PREPARING
   record for inspection. If it succeeds, a durable local original exists and can be resolved.
5. Missing local record after later successor supersession or dismissal: Reconstructing from Drive
   when successor was already superseded or when dismissal occurred locally never fabricates
   active pending or resolved state.
6. Fail-closed on storage errors and corrupt registry: Corrupt files or missing mandatory pending IDs
   raise StorageInconsistentError rather than silently continuing.
7. Idempotent reconciliation: Running reconciliation repeatedly produces no duplicate records.
"""

import unittest
import tempfile
import shutil
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from okf_memory.models import (
    CardStatus,
    PendingStatus,
    ClaimStatus,
    StorageInconsistentError,
    SourceRef,
    PendingCorrectionRecord,
    MemoryCard,
    Proposal,
)
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.mailbox import FictionalMailbox, FictionalEmailMessage
from okf_memory.secretary import AISecretary


class TestPendingCreationFailureRecovery(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="okf_crash_rec_test_")
        self.state_dir = Path(self.temp_dir) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.adapter = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=self.adapter,
            drive_folder_name="OKF-Memory-Crash-Test",
        )
        self.secretary = AISecretary(
            authority=self.authority,
            agent_name="ai_secretary_crash_test",
        )
        # Fixed clock: messages are dated relative to it and every ingest passes it, so results never depend on today's date.
        self.ref_time = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_msg(self, msg_id: str, thread_id: str, subject: str, body: str, days_ago: int = 2) -> FictionalEmailMessage:
        date_str = (self.ref_time - timedelta(days=days_ago)).isoformat()
        return FictionalEmailMessage(
            message_id=msg_id,
            thread_id=thread_id,
            date=date_str,
            sender="carol@acme-corp-com.invalid",
            recipient="me@mybusiness-com.invalid",
            subject=subject,
            body=body,
        )

    def test_reproduce_post_commit_registry_failure_causes_loss_and_suppression(self):
        """Reproduce gap: Drive card exists but local registry record missing.
        Without reconciliation, re-ingestion is suppressed while review queue is empty.
        With reconciliation, the record is restored as RECOVERY_UNVERIFIED and barred from resolution.
        """
        # Step 1: Ingest initial active contract card
        msg1 = self._make_msg(
            "msg-init-001",
            "th-acme-100",
            "Agreement terms",
            "We agreed to the retainer contract at $4,500/month starting Dec 1.",
        )
        res1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)
        self.assertEqual(len(res1["created_cards"]), 1)
        init_cid = res1["created_cards"][0]["card_id"]

        # Step 2: Ingest ambiguous correction message
        msg2 = self._make_msg(
            "msg-corr-002",
            "th-acme-100",
            "Correction to agreement",
            "Correction: The retainer contract is actually $5,500/month starting Dec 1.",
        )
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)
        self.assertEqual(len(res2["pending_corrections"]), 1)
        pending_id = res2["pending_corrections"][0]["pending_id"]
        pending_cid = res2["created_cards"][0]["card_id"]

        # Step 3: Simulate crash/failure right after Drive commit by deleting local pending file
        pending_dir = self.state_dir / "pending"
        self.assertTrue(pending_dir.exists())
        shutil.rmtree(pending_dir)
        pending_dir.mkdir(parents=True, exist_ok=True)

        # Demonstrate raw registry is empty without reconciliation
        raw_local_records = self.authority.list_pending_records()
        self.assertEqual(len(raw_local_records), 0, "Raw local pending directory is missing the record")

        # Demonstrate that without recovery, Drive snapshot has the source message ref
        active_snap = self.authority.get_active_snapshot()
        self.assertIn(pending_cid, active_snap["cards"])
        self.assertEqual(active_snap["cards"][pending_cid]["status"], CardStatus.PENDING_RESOLUTION.value)

        # Step 4: Calling list_pending_corrections triggers storage reconciliation
        pending_list = self.secretary.list_pending_corrections()
        self.assertEqual(len(pending_list), 1, "Storage reconciliation must restore orphan pending card")
        reconciled = pending_list[0]
        self.assertEqual(reconciled["pending_card_id"], pending_cid)
        self.assertEqual(reconciled["status"], PendingStatus.RECOVERY_UNVERIFIED.value)
        self.assertTrue(reconciled["raw_facts"]["is_recovery_unverified"])

        # Step 5: Source deduplication still correctly recognizes message_id as ingested
        sources = self.secretary._get_already_recorded_sources()
        self.assertIn("msg-corr-002", sources)
        res_reingest = self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)
        self.assertEqual(res_reingest["already_ingested_skipped_count"], 1)

        # Step 6: Resolving this unverified reconstructed record MUST fail closed
        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.resolve_pending_correction(
                pending_id=reconciled["pending_id"],
                target_card_id=init_cid,
                expected_revision=1,
                evidence="Trying to resolve unverified reconstructed record",
                caller_provenance={"user": "local_operator"},
            )
        self.assertIn("recovery_unverified", str(ctx.exception).lower())

        # Step 7: Dismissing this unverified reconstructed record MUST also fail closed
        with self.assertRaises(StorageInconsistentError) as ctx_d:
            self.secretary.dismiss_pending_correction(
                pending_id=reconciled["pending_id"],
                reason="Trying to dismiss unverified reconstructed record",
                caller_provenance={"user": "local_operator"},
            )
        self.assertIn("recovery_unverified", str(ctx_d.exception).lower())

    def test_durable_presave_closes_post_commit_gap_with_durable_local_original(self):
        """During normal ingestion, pre-save creates a durable local original BEFORE commit,
        allowing trusted resolution to proceed safely.
        """
        msg1 = self._make_msg("msg-init-101", "th-acme-200", "Terms", "We agreed to retainer $3,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        msg2 = self._make_msg("msg-corr-102", "th-acme-200", "Correction", "Actually the retainer is $3,500/month.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)
        pending_id = res2["pending_corrections"][0]["pending_id"]

        # Local original exists with status PENDING
        prec = self.authority.get_pending_record(pending_id)
        self.assertIsNotNone(prec)
        self.assertEqual(prec.status, PendingStatus.PENDING)
        self.assertFalse(prec.raw_facts.get("is_recovery_unverified", False))

        # Resolution succeeds with durable local original
        res = self.secretary.resolve_pending_correction(
            pending_id=pending_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Reconciled operator resolution for $3,500",
            caller_provenance={"user": "admin", "channel": "local_cli"},
            request_id="req-fresh-001",
        )
        self.assertEqual(res["status"], "RESOLVED")
        self.assertEqual(res["predecessor_card_id"], "okf-0001")

    def test_exception_during_transaction_never_deletes_record_and_keeps_preparing_barred(self):
        """When execute_transaction raises, local record must NEVER be deleted (avoiding any
        assumption that an exception proves rollback). It conservatively remains PREPARING even
        when absent from active snapshot (never inferring abort from absence).
        Resolution and dismissal remain strictly barred.
        """
        msg1 = self._make_msg("msg-init-201", "th-acme-300", "Terms", "Retainer agreement $2,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        msg2 = self._make_msg("msg-corr-202", "th-acme-300", "Correction", "Retainer is actually $2,500/month.")

        orig_execute = self.authority.execute_transaction

        def failing_execute(proposal, actor=None):
            if proposal.proposed_card and proposal.proposed_card.status == CardStatus.PENDING_RESOLUTION:
                raise RuntimeError("Simulated network timeout during Drive transaction write")
            return orig_execute(proposal, actor=actor)

        with patch.object(self.authority, "execute_transaction", side_effect=failing_execute):
            with self.assertRaises(RuntimeError):
                self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)

        # Invariant 1: Local record was NOT deleted! It remains in PREPARING status
        pending_files = list((self.state_dir / "pending").glob("pending-*.json"))
        self.assertEqual(len(pending_files), 1, "Exception must NEVER delete record on uncertain outcome")
        prec_data = json.loads(pending_files[0].read_text(encoding="utf-8"))
        self.assertEqual(prec_data["status"], PendingStatus.PREPARING.value)

        # Invariant 2: Resolution while in PREPARING status is barred
        with self.assertRaises(StorageInconsistentError):
            self.secretary.resolve_pending_correction(
                pending_id=prec_data["pending_id"],
                target_card_id="okf-0001",
                expected_revision=1,
                evidence="Trying to resolve PREPARING record",
                caller_provenance={"user": "admin"},
            )

        # Invariant 3: Dismissal while in PREPARING status is barred
        with self.assertRaises(StorageInconsistentError):
            self.secretary.dismiss_pending_correction(
                pending_id=prec_data["pending_id"],
                reason="Trying to dismiss PREPARING record",
                caller_provenance={"user": "admin"},
            )

        # Invariant 4: Reconciliation checks snapshot; sees card absent, CONSERVATIVELY KEEPS PREPARING
        # (NEVER infers abort from absence!)
        self.secretary.reconcile_pending_records_from_storage()
        reconciled_rec = self.authority.get_pending_record(prec_data["pending_id"])
        self.assertEqual(reconciled_rec.status, PendingStatus.PREPARING, "Must never infer abort from absence")

        # Invariant 5: Deduplication does NOT suppress re-ingestion because PREPARING card never committed
        sources = self.secretary._get_already_recorded_sources()
        self.assertNotIn("msg-corr-202", sources, "Uncommitted PREPARING record must not suppress re-ingestion")

    def test_concurrency_and_indeterminate_restart_preserves_preparing_until_committed(self):
        """A PREPARING record across process restart remains PREPARING and barred until
        a concurrent or delayed transaction authoritatively commits the card to Drive.
        """
        # Step 1: Pre-save a PREPARING record simulating an in-flight / indeterminate transaction
        pending_id = "pend-in-flight-001"
        card_id = "okf-0002"
        prec = PendingCorrectionRecord(
            pending_id=pending_id,
            message_id="msg-inflight-01",
            thread_id="th-inflight",
            date=self.ref_time.isoformat(),
            sender="carol@acme.test",
            subject="Fee update in flight",
            extracted_summary="In flight update",
            status=PendingStatus.PREPARING,
            pending_card_id=card_id,
            candidate_card_ids=["okf-0001"],
        )
        self.authority.save_pending_record(prec)

        # Step 2: Fresh process / authority instance
        fresh_authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=self.adapter,
            drive_folder_name="OKF-Memory-Crash-Test",
        )
        fresh_secretary = AISecretary(
            authority=fresh_authority,
            agent_name="fresh_ai_secretary",
        )

        # Before commit: card absent from Drive. Reconciliation retains PREPARING
        fresh_secretary.reconcile_pending_records_from_storage()
        rec_check = fresh_authority.get_pending_record(pending_id)
        self.assertEqual(rec_check.status, PendingStatus.PREPARING)

        # Barred from resolve and dismiss
        with self.assertRaises(StorageInconsistentError):
            fresh_secretary.resolve_pending_correction(
                pending_id=pending_id,
                target_card_id="okf-0001",
                expected_revision=1,
                evidence="Cannot resolve uncommitted",
                caller_provenance={"user": "admin"},
            )
        with self.assertRaises(StorageInconsistentError):
            fresh_secretary.dismiss_pending_correction(
                pending_id=pending_id,
                reason="Cannot dismiss uncommitted",
                caller_provenance={"user": "admin"},
            )

        # Step 3: Now the delayed Drive transaction authoritatively commits
        card = MemoryCard(
            id=card_id,
            title="Fee update in flight",
            summary="In flight update",
            tags=["thread:th-inflight", f"pending:{pending_id}", "candidate:okf-0001", "negated_quoted:false"],
            status=CardStatus.PENDING_RESOLUTION,
            decision="Customer agreement (Pending Resolution)",
            reason=f"Ambiguous correction target [pending:{pending_id}]",
            source_refs=[SourceRef(ref_id="msg-inflight-01", source_type="gmail_message")],
        )
        prop = Proposal(
            proposal_id="prop-delayed-commit",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Delayed commit of in-flight card",
        )
        prop.approve_as_routine_ai(agent_name="ai_secretary", statement="Delayed commit")
        fresh_authority.execute_transaction(prop, actor="ai_secretary")

        # Step 4: Now reconciliation sees the committed card, verifies it, and promotes to PENDING
        fresh_secretary.reconcile_pending_records_from_storage()
        rec_promoted = fresh_authority.get_pending_record(pending_id)
        self.assertEqual(rec_promoted.status, PendingStatus.PENDING)

        # Now appears in open pending review list!
        open_items = fresh_secretary.list_pending_corrections(status="pending")
        self.assertEqual(len(open_items), 1)
        self.assertEqual(open_items[0]["pending_id"], pending_id)

    def test_post_commit_exception_reconciliation_verifies_and_promotes(self):
        """If a crash or failure occurs immediately after Drive commit before local record
        can be promoted to PENDING, reconciliation verifies the exact committed card on Drive
        and safely promotes the PREPARING record to PENDING.
        """
        msg1 = self._make_msg("msg-init-801", "th-acme-800", "Terms", "Retainer agreement $4,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        msg2 = self._make_msg("msg-corr-802", "th-acme-800", "Correction", "Retainer is actually $4,500/month.")

        orig_execute = self.authority.execute_transaction

        # Hook execute_transaction to simulate crash immediately after Drive commit
        committed_pending_id = None
        def crash_immediately_post_commit(proposal, actor=None):
            nonlocal committed_pending_id
            res = orig_execute(proposal, actor=actor)
            if proposal.proposed_card and proposal.proposed_card.status == CardStatus.PENDING_RESOLUTION:
                # Extract pending_id from tags
                for t in proposal.proposed_card.tags:
                    if t.startswith("pending:"):
                        committed_pending_id = t.split("pending:", 1)[1]
                raise RuntimeError("Simulated process crash immediately post Drive commit")
            return res

        with patch.object(self.authority, "execute_transaction", side_effect=crash_immediately_post_commit):
            with self.assertRaises(RuntimeError):
                self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)

        self.assertIsNotNone(committed_pending_id)

        # Before reconciliation: local record is in PREPARING status
        prec = self.authority.get_pending_record(committed_pending_id)
        self.assertEqual(prec.status, PendingStatus.PREPARING)

        # Drive snapshot actually contains the card!
        snap = self.authority.get_active_snapshot()
        self.assertIn("okf-0002", snap["cards"])

        # Running reconciliation verifies the committed Drive card and promotes to PENDING
        self.secretary.reconcile_pending_records_from_storage()
        prec_after = self.authority.get_pending_record(committed_pending_id)
        self.assertEqual(prec_after.status, PendingStatus.PENDING, "Committed Drive card must promote PREPARING to PENDING")

        # Now trusted resolution succeeds!
        res = self.secretary.resolve_pending_correction(
            pending_id=committed_pending_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Reconciled resolution after post-commit recovery",
            caller_provenance={"user": "admin"},
        )
        self.assertEqual(res["status"], "RESOLVED")

    def test_crash_before_transaction_bars_resolution_and_dismissal(self):
        """A record saved in PREPARING where transaction was never initiated remains barred."""
        prec = PendingCorrectionRecord(
            pending_id="pend-crash-pre-tx",
            message_id="msg-crash-001",
            thread_id="th-crash",
            date=self.ref_time.isoformat(),
            sender="alice@example.com",
            subject="Crash test",
            extracted_summary="Summary",
            status=PendingStatus.PREPARING,
            pending_card_id="okf-9999",
        )
        self.authority.save_pending_record(prec)

        # Resolution barred
        with self.assertRaises(StorageInconsistentError):
            self.secretary.resolve_pending_correction(
                pending_id=prec.pending_id,
                target_card_id="okf-0001",
                expected_revision=1,
                evidence="Cannot resolve",
                caller_provenance={"user": "admin"},
            )

        # Dismissal barred
        with self.assertRaises(StorageInconsistentError):
            self.secretary.dismiss_pending_correction(
                pending_id=prec.pending_id,
                reason="Cannot dismiss",
                caller_provenance={"user": "admin"},
            )

    def test_reconciliation_is_idempotent(self):
        """Reconciliation run multiple times produces no duplicates or corruption."""
        msg1 = self._make_msg("msg-init-301", "th-acme-400", "Terms", "Retainer agreement $6,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        msg2 = self._make_msg("msg-corr-302", "th-acme-400", "Correction", "Retainer is actually $7,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)

        # Local record already exists
        rec1 = self.secretary.reconcile_pending_records_from_storage()
        self.assertEqual(len(rec1), 0, "No records to reconcile when local record already exists")

        # Delete local record to force 1 recovery
        shutil.rmtree(self.state_dir / "pending")
        (self.state_dir / "pending").mkdir(parents=True, exist_ok=True)

        rec2 = self.secretary.reconcile_pending_records_from_storage()
        self.assertEqual(len(rec2), 1, "Should reconcile exactly 1 orphan card")

        # Immediately run again
        rec3 = self.secretary.reconcile_pending_records_from_storage()
        self.assertEqual(len(rec3), 0, "Subsequent run should find 0 un-reconciled cards")

        # Listing pending records shows exactly 1 item
        pending = self.secretary.list_pending_corrections()
        self.assertEqual(len(pending), 1)

    def test_missing_local_record_after_later_successor_supersession_or_dismissal(self):
        """When local state is lost after later successor supersession or local dismissal,
        reconstruction from Drive cards alone must NOT assume active pending or resolved status;
        it must remain RECOVERY_UNVERIFIED and bar resolution/dismissal.
        """
        # Step 1: Ingest initial card and pending correction
        msg1 = self._make_msg("msg-init-601", "th-acme-600", "Terms", "Retainer $10,000/month.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        msg2 = self._make_msg("msg-corr-602", "th-acme-600", "Correction", "Retainer is $11,000/month.")
        res2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]), reference_time=self.ref_time)
        p_id = res2["pending_corrections"][0]["pending_id"]

        # Step 2: Resolve the correction, creating successor okf-0003
        res = self.secretary.resolve_pending_correction(
            pending_id=p_id,
            target_card_id="okf-0001",
            expected_revision=1,
            evidence="Owner verbal consent",
            caller_provenance={"user": "admin"},
        )
        succ_id = res["successor_card_id"]

        # Step 3: Now simulate a later conversation that supersedes okf-0003 with okf-0004
        succ_card_read = self.authority.read_card_with_provenance(succ_id)["card"]
        new_card = MemoryCard(
            id="okf-0004",
            title="Final Retainer Agreement",
            summary="Retainer adjusted to $12,000/month",
            tags=["thread:th-acme-600", "secretary"],
            status=CardStatus.ACTIVE,
            revision=succ_card_read["revision"] + 1,
            supersedes=succ_id,
            body_markdown="Final updated terms.",
        )
        prop = Proposal(
            proposal_id="prop-later-supersede",
            action_type="supersede",
            target_card_id=succ_id,
            proposed_card=new_card,
            expected_revision=succ_card_read["revision"],
            reason="Later contract amendment",
        )
        prop.approve_as_routine_ai(agent_name="ai_secretary", statement="Amending retainer")
        self.authority.execute_transaction(prop, actor="ai_secretary")

        # Invariant: okf-0003 is now SUPERSEDED
        snap_after = self.authority.get_active_snapshot()
        self.assertEqual(snap_after["cards"][succ_id]["status"], CardStatus.SUPERSEDED.value)

        # Step 4: Now local state is wiped (simulating local disk corruption)
        shutil.rmtree(self.state_dir / "pending")
        (self.state_dir / "pending").mkdir(parents=True, exist_ok=True)

        # Step 5: Reconciliation reconstructs from Drive
        recovered = self.secretary.reconcile_pending_records_from_storage()
        self.assertEqual(len(recovered), 1)
        rec_item = recovered[0]

        # The reconstructed item MUST be marked RECOVERY_UNVERIFIED, NOT PENDING
        self.assertEqual(rec_item["status"], PendingStatus.RECOVERY_UNVERIFIED.value)
        self.assertTrue(rec_item["raw_facts"]["is_recovery_unverified"])

        # Resolution and dismissal MUST be barred
        with self.assertRaises(StorageInconsistentError):
            self.secretary.resolve_pending_correction(
                pending_id=p_id,
                target_card_id="okf-0001",
                expected_revision=1,
                evidence="Attempting resolution on unverified record",
                caller_provenance={"user": "admin"},
            )

        with self.assertRaises(StorageInconsistentError):
            self.secretary.dismiss_pending_correction(
                pending_id=p_id,
                reason="Attempting dismissal on unverified record",
                caller_provenance={"user": "admin"},
            )

    def test_reconciliation_fails_closed_on_missing_pending_id(self):
        """Pending card missing mandatory pending_id must raise StorageInconsistentError."""
        card_id = "okf-0097"
        card = MemoryCard(
            id=card_id,
            title="Corrupted Pending Card",
            summary="Corrupt pending card",
            tags=["thread:th-corrupt"],
            status=CardStatus.PENDING_RESOLUTION,
            reason="Corrupt reason with no pending marker",
        )
        prop = Proposal(
            proposal_id="prop-test-corrupt-pending",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test corrupted card",
        )
        prop.approve_as_routine_ai(agent_name="ai_secretary", statement="Test approve")
        self.authority.execute_transaction(prop, actor="ai_secretary")

        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.reconcile_pending_records_from_storage()
        self.assertIn("missing mandatory pending_id", str(ctx.exception).lower())

    def test_reconciliation_fails_closed_on_corrupted_local_registry(self):
        """If a local pending record file is corrupted JSON, reconciliation fails closed."""
        msg1 = self._make_msg("msg-init-701", "th-acme-700", "Terms", "Retainer agreement.")
        self.secretary.ingest_mailbox(FictionalMailbox([msg1]), reference_time=self.ref_time)

        pending_dir = self.state_dir / "pending"
        pending_dir.mkdir(parents=True, exist_ok=True)
        bad_file = pending_dir / "pending-corrupted.json"
        bad_file.write_text("{this is not valid json", encoding="utf-8")

        with self.assertRaises(StorageInconsistentError) as ctx:
            self.secretary.reconcile_pending_records_from_storage()
        self.assertIn("corrupted pending record", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
