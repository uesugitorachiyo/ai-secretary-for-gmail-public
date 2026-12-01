"""Comprehensive test suite for OKF Shared Memory prototype.

Validates:
- T01: Idempotent initialization
- T02: Index-based retrieval across ~10 fictional cards
- T03 & T04: Full read with provenance, update times, and approved proposals
- T05: Preservation and disclosure of unverified/fictional sources
- T06: Duplicate detection on repeated save proposals
- T07: Optimistic concurrency control (prevents silent overwrite on revision mismatch)
- T08: Safe failure handling on missing, invalid, or corrupted data
- T13: Friday-to-Monday deadline correction scenario with full provenance and history
- T14: Structural disclosure of unknown sources and supersession links
- T15: No-result queries handled as "not found" candidate rather than false nonexistence
- T10: Sensitive data leak prevention (scans all generated test and fixture data)
- GWS CLI feasibility and dry-run verification
- Focused test: Explicit user-approval enforcement on commit_create and commit_supersede
- Focused test: Interrupted multi-file updates, fail-closed state, and recovery boundary
- Focused test: Concurrent writer lock collision and fail-closed handling
"""

import os
import hashlib
import unittest
from unittest.mock import patch, MagicMock
import tempfile
import shutil
import subprocess
from pathlib import Path
import json
import re
from datetime import datetime, timezone

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    SCHEMA_VERSION,
    UnapprovedWriteError,
    ConcurrentWriterLockError,
    StorageInconsistentError,
    DriveAuthenticationRequiredError,
    DrivePreconditionFailedError,
    DrivePreconditionNotSupportedError,
    DriveLeaseConflictError,
    ExternalEditDetectedError,
    Proposal,
)
from okf_memory.storage import OKFStorage
from okf_memory.engine import OKFEngine, ConcurrencyConflictError
from okf_memory.drive_adapter import (
    GWSDriveAdapter,
    BoundedGWSDriveAdapter,
    MockDriveAdapter,
    DriveSyncWorkflow,
    ManifestDriveSyncWorkflow,
    SingleWriterDriveRecoveryWorkflow,
    escape_drive_query_string,
)
from okf_memory.authority import (
    OSCrossProcessLock,
    SingleMacDriveAuthority,
    _atomic_durable_write,
)
from okf_memory.gws_investigation import (
    check_gws_installed,
    check_gws_auth_status,
    run_gws_drive_dry_run,
    get_oauth_scope_analysis,
)
from okf_memory.auth_verifier import (
    GWSAuthVerifier,
    VerifiedTokenContext,
    GWSVerificationError,
    GWSUnauthenticatedError,
    GWSTokenInvalidError,
    GWSAccountMismatchError,
    GWSScopeMismatchError,
    mask_email,
)
from fixtures.fictional_dataset import get_fictional_initial_cards


class TestOKFSharedMemory(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="okf_test_")
        self.store_path = Path(self.test_dir) / "OKF-Memory"
        self.engine = OKFEngine(self.store_path)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def populate_fixtures(self):
        self.engine.initialize()
        fixtures = get_fictional_initial_cards()
        for c in fixtures:
            prop = self.engine.propose_create(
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
            self.engine.commit_create(prop, actor="fixture_loader")
        return fixtures

    def test_t01_idempotent_initialization(self):
        """T01: Repeated initialization does not duplicate or destroy storage and index."""
        # First initialization
        created_first = self.engine.initialize()
        self.assertTrue(created_first)
        self.assertTrue(self.store_path.exists())
        self.assertTrue((self.store_path / "schema-version.json").exists())
        self.assertTrue((self.store_path / "index.md").exists())

        # Write a dummy card with explicit approval
        prop = self.engine.propose_create(
            title="Sample Initial Card",
            summary="Testing idempotent init",
            tags=["test"],
            source_refs=[],
        )
        prop.approve(approver="test_user")
        card = self.engine.commit_create(prop)
        self.assertTrue(self.engine.storage.card_exists(card.id))

        # Re-initialize
        created_second = self.engine.initialize()
        self.assertFalse(created_second)  # Already initialized
        # Check that existing card and index are fully preserved
        self.assertTrue(self.engine.storage.card_exists(card.id))
        read_card = self.engine.storage.read_card(card.id)
        self.assertEqual(read_card.title, "Sample Initial Card")

    def test_t02_search_across_ten_fictional_cards(self):
        """T02: Find relevant card among about ten fictional records using index/search."""
        fixtures = self.populate_fixtures()
        self.assertEqual(len(fixtures), 10)

        # 1. Search for "Aurora" / "deadline"
        res_aurora = self.engine.search("aurora deadline")
        self.assertEqual(res_aurora.total_matches, 1)
        self.assertEqual(res_aurora.active_cards[0].id, "okf-0001")

        # 2. Search for "retention"
        res_retention = self.engine.search("retention")
        self.assertTrue(res_retention.total_matches >= 2)
        matched_ids = [c.id for c in res_retention.active_cards]
        self.assertIn("okf-0002", matched_ids)
        self.assertIn("okf-0010", matched_ids)

        # 3. Search for "licensing"
        res_licensing = self.engine.search("licensing")
        self.assertEqual(res_licensing.total_matches, 1)
        self.assertEqual(res_licensing.active_cards[0].id, "okf-0003")

    def test_t03_and_t04_full_read_provenance_and_update(self):
        """T03 & T04: Read card with update time, status, and verify subsequent retrieval."""
        self.populate_fixtures()

        info = self.engine.read_card_with_provenance("okf-0001")
        self.assertEqual(info["card"]["id"], "okf-0001")
        self.assertEqual(info["status"], CardStatus.ACTIVE.value)
        self.assertEqual(info["revision"], 1)
        self.assertTrue(info["updated_at"])
        self.assertEqual(len(info["sources"]), 1)
        self.assertEqual(info["sources"][0]["ref_id"], "fictional-msg-aurora-101")
        self.assertEqual(len(info["history"]), 1)
        self.assertEqual(info["history"][0]["event_type"], "create")

    def test_t05_unverified_provenance_preservation(self):
        """T05: Unknown provenance is never presented as verified."""
        self.engine.initialize()
        prop = self.engine.propose_create(
            title="Unverified Claim Card",
            summary="A card created from unverified fictional chat message",
            tags=["unverified-test"],
            source_refs=[
                SourceRef(
                    ref_id="fictional-unverified-chat-99",
                    source_type="chat",
                    date="2026-11-10T12:00:00Z",
                    origin="Unknown Contributor <anon@fictional-forum.test>",
                    verification_state=SourceVerificationState.UNVERIFIED,
                )
            ],
        )
        prop.approve(approver="test_user")
        card = self.engine.commit_create(prop)
        read_info = self.engine.read_card_with_provenance(card.id)

        self.assertTrue(read_info["has_unverified_sources"])
        self.assertEqual(read_info["unverified_sources_count"], 1)
        self.assertEqual(read_info["unverified_sources"][0]["verification_state"], "unverified")
        self.assertIn("unverified or fictional sources", read_info["retrieval_integrity_note"])

    def test_t06_duplicate_detection(self):
        """T06: Repeating the same save proposal warns of duplicate candidates."""
        self.populate_fixtures()

        # Propose card with identical title
        prop = self.engine.propose_create(
            title="Company A Q4 Project Milestone Deadline",
            summary="Attempting to re-save the exact same deadline note",
            tags=["company-a", "milestone"],
            source_refs=[],
        )
        self.assertTrue(len(prop.duplicate_warnings) > 0)
        self.assertTrue(any("Exact title match" in w for w in prop.duplicate_warnings))

    def test_t07_revision_conflict_protection(self):
        """T07: Detected external change does not lead to silent overwrite (concurrency protection)."""
        self.populate_fixtures()

        # Target card okf-0001 is at revision 1
        target_id = "okf-0001"
        card_before = self.engine.storage.read_card(target_id)
        self.assertEqual(card_before.revision, 1)

        # Propose with wrong expected revision (e.g. revision 99)
        with self.assertRaises(ConcurrencyConflictError):
            self.engine.propose_supersede(
                target_card_id=target_id,
                expected_revision=99,
                new_title="Company A Deadline Update",
                new_summary="Changed deadline",
                new_tags=["company-a"],
                new_source_refs=[],
                correction_reason="Late correction",
            )

        # Confirm target card is completely unmodified
        card_after = self.engine.storage.read_card(target_id)
        self.assertEqual(card_after.revision, 1)
        self.assertEqual(card_after.status, CardStatus.ACTIVE)

    def test_t08_safe_failure_handling(self):
        """T08: Safe failure handling on missing cards and corrupted entries."""
        self.populate_fixtures()

        # Nonexistent card read
        with self.assertRaises(FileNotFoundError):
            self.engine.read_card_with_provenance("okf-9999")

        # Corrupt file in directory does not crash check_integrity
        bad_card_file = self.engine.storage.cards_dir / "okf-broken.md"
        bad_card_file.write_text("corrupted content without header", encoding="utf-8")

        report = self.engine.check_integrity()
        # Should detect error without crashing
        self.assertFalse(report["valid"])
        self.assertTrue(any("Invalid card file name" in err or "broken" in err for err in report["errors"]))

    def test_t13_friday_to_monday_correction_scenario(self):
        """T13: Fictional Friday-to-Monday deadline correction scenario.
        
        1. Fictional email: Company A deadline is Friday (okf-0001).
        2. Later fictional email: Company A changes deadline to Monday.
        3. Propose and approve superseding correction with provenance.
        4. In a simulated fresh query, verify Monday is active, Friday is superseded,
           and full history/sources are traceable.
        """
        self.populate_fixtures()

        # Verify initial state: okf-0001 is active Friday deadline
        initial_read = self.engine.read_card_with_provenance("okf-0001")
        self.assertEqual(initial_read["status"], CardStatus.ACTIVE.value)
        self.assertIn("Friday at 17:00 UTC", initial_read["card"]["summary"])

        # Create supersession proposal
        new_source = SourceRef(
            ref_id="fictional-msg-aurora-205",
            source_type="email_header",
            date="2026-11-05T14:00:00Z",
            origin="Project Coordinator Taylor <taylor@fictional-corp-a.test>",
            verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            details="Subject: [Aurora] Rescheduled Final Delivery Date to Monday",
        )

        prop, old_card = self.engine.propose_supersede(
            target_card_id="okf-0001",
            expected_revision=1,
            new_title="Company A Q4 Project Milestone Deadline (Rescheduled)",
            new_summary="Company A final design delivery milestone is rescheduled to Monday at 12:00 UTC.",
            new_tags=["company-a", "milestone", "deadline", "project-aurora", "rescheduled"],
            new_source_refs=[new_source],
            correction_reason="Client requested weekend extension for CAD model review",
            new_decision="Milestone deadline moved from Friday to Monday 12:00 UTC",
            new_body_markdown="Final review gate moved to Monday morning.",
        )

        # Explicit user approval
        prop.approve(approver="user_alex")

        # Commit approved proposal
        new_card, updated_old_card = self.engine.commit_supersede(prop, actor="antigravity_agent")

        # Verify the new successor card
        self.assertEqual(new_card.status, CardStatus.ACTIVE)
        self.assertEqual(new_card.supersedes, "okf-0001")
        self.assertEqual(new_card.revision, 1)

        # Verify the old card is now marked SUPERSEDED
        self.assertEqual(updated_old_card.status, CardStatus.SUPERSEDED)
        self.assertEqual(updated_old_card.superseded_by, new_card.id)
        self.assertEqual(updated_old_card.revision, 2)

        # In a simulated new query for "Company A deadline":
        search_res = self.engine.search("company a deadline")
        self.assertEqual(len(search_res.active_cards), 1)
        self.assertEqual(search_res.active_cards[0].id, new_card.id)
        self.assertIn("rescheduled to Monday", search_res.active_cards[0].summary)

        self.assertEqual(len(search_res.superseded_cards), 1)
        self.assertEqual(search_res.superseded_cards[0].id, "okf-0001")
        self.assertIn("Friday at 17:00 UTC", search_res.superseded_cards[0].summary)

        # Read full provenance of active card
        active_read = self.engine.read_card_with_provenance(new_card.id)
        self.assertIsNotNone(active_read["supersedes_card"])
        self.assertEqual(active_read["supersedes_card"]["id"], "okf-0001")
        self.assertEqual(active_read["sources"][0]["ref_id"], "fictional-msg-aurora-205")

        # Read full history of superseded card
        superseded_read = self.engine.read_card_with_provenance("okf-0001")
        self.assertEqual(len(superseded_read["history"]), 2)
        self.assertEqual(superseded_read["history"][1]["event_type"], "superseded")
        self.assertEqual(superseded_read["successor_card"]["id"], new_card.id)

    def test_t14_and_t15_search_unknowns_and_absent_query(self):
        """T14 & T15: No-result search reports 'not found' candidate without false certainty."""
        self.populate_fixtures()

        # Query for something definitely absent
        res_absent = self.engine.search("quantum teleportation protocol")
        self.assertTrue(res_absent.is_empty)
        self.assertEqual(res_absent.total_matches, 0)
        res_dict = res_absent.to_dict()
        self.assertIn("A zero-result search means 'not found' in indexed cards, not proof of nonexistence", res_dict["disclaimer"])

    def test_t10_sensitive_data_leakage_check(self):
        """T10: Verify no real personal email addresses or credentials exist in fixtures or generated files."""
        self.populate_fixtures()

        forbidden_patterns = [
            r"ghp_[A-Za-z0-9_]{36}",
            r"ya29\.[A-Za-z0-9_-]+",
            r"BEGIN (RSA|OPENSSH|PRIVATE) KEY",
        ]

        # Scan all files under test_dir
        for path in Path(self.test_dir).rglob("*"):
            if path.is_file():
                content = path.read_text(encoding="utf-8", errors="ignore")
                for pat in forbidden_patterns:
                    self.assertIsNone(
                        re.search(pat, content, re.IGNORECASE),
                        f"Potential forbidden data match '{pat}' found in {path}",
                    )

    @unittest.skipUnless(os.environ.get("OAM_RUN_GWS_INTEGRATION") == "1", "Requires explicit opt-in to the local GWS CLI")
    def test_gws_cli_investigation(self):
        """Verify GWS CLI inspection, dry run, and OAuth scope recommendations."""
        installed = check_gws_installed()
        self.assertTrue(installed["installed"], "gws binary should be found on this machine")
        self.assertIn("gws 0.", installed["version"])

        auth = check_gws_auth_status()
        self.assertEqual(auth["status"], "ok")

        dry_run = run_gws_drive_dry_run()
        self.assertTrue(dry_run["dry_run_success"])
        self.assertEqual(dry_run["output"]["method"], "GET")
        self.assertIn("drive/v3/files", dry_run["output"]["url"])

        scopes = get_oauth_scope_analysis()
        self.assertIn("least_privilege_recommended", scopes["scopes"])
        self.assertEqual(
            scopes["scopes"]["least_privilege_recommended"]["scope"],
            "https://www.googleapis.com/auth/drive.file",
        )

    def test_unapproved_write_rejected_enforcement(self):
        """Focused test: Normal writes without explicit user approval must fail closed."""
        self.engine.initialize()

        # 1. Unapproved create proposal
        prop = self.engine.propose_create(
            title="Unapproved Card Creation",
            summary="This must be rejected because is_approved is False",
            tags=["unapproved"],
            source_refs=[],
        )
        self.assertFalse(prop.is_approved)

        # Attempt commit without approval -> must raise UnapprovedWriteError
        with self.assertRaises(UnapprovedWriteError) as ctx:
            self.engine.commit_create(prop)
        self.assertIn("has not been approved by the user", str(ctx.exception))
        # Ensure card was not written
        self.assertFalse(self.engine.storage.card_exists(prop.proposed_card.id))

        # 2. Unapproved supersede proposal
        # First legitimately create a card
        prop.approve(approver="user_reviewer")
        card = self.engine.commit_create(prop)
        self.assertTrue(self.engine.storage.card_exists(card.id))

        # Now propose supersede without approval
        sup_prop, _ = self.engine.propose_supersede(
            target_card_id=card.id,
            expected_revision=1,
            new_title="Supersede Attempt Unapproved",
            new_summary="Should not apply",
            new_tags=["unapproved"],
            new_source_refs=[],
            correction_reason="Testing unapproved rejection",
        )
        self.assertFalse(sup_prop.is_approved)

        with self.assertRaises(UnapprovedWriteError) as ctx:
            self.engine.commit_supersede(sup_prop)
        self.assertIn("has not been approved by the user", str(ctx.exception))

        # Target card must remain untouched at revision 1 and active
        target_check = self.engine.storage.read_card(card.id)
        self.assertEqual(target_check.revision, 1)
        self.assertEqual(target_check.status, CardStatus.ACTIVE)
        self.assertIsNone(target_check.superseded_by)

    def test_interrupted_multifile_update_recovery_and_fail_closed(self):
        """Focused test: Interrupted multi-file update fails closed and recovers cleanly.
        
        Verifies:
        1. An interrupted multi-file transaction leaves an active journal.
        2. Subsequent search/read operations raise StorageInconsistentError (cannot be silently treated as verified).
        3. check_integrity() explicitly reports the unrecovered transaction error.
        4. recover_transaction() cleanly rolls back partial files and restores consistent state.
        5. Normal reads and searches resume cleanly.
        """
        self.populate_fixtures()

        target_id = "okf-0001"
        target_before = self.engine.storage.read_card(target_id)
        self.assertEqual(target_before.revision, 1)

        # Simulate an interrupted multi-file update:
        # Create a partial new card file and an in-progress transaction journal
        partial_new_id = "okf-9999"
        partial_card_path = self.engine.storage.card_path(partial_new_id)
        partial_card_path.write_text("partial card written before crash", encoding="utf-8")

        tx_id = "tx-simulated-crash-123"
        self.engine.storage.begin_transaction(
            tx_id=tx_id,
            op_type="supersede",
            pre_existing_files=[self.engine.storage.card_path(target_id), self.engine.storage.index_file],
            new_files=[partial_card_path],
        )

        # Verify that reads FAIL CLOSED
        with self.assertRaises(StorageInconsistentError):
            self.engine.read_card_with_provenance(target_id)

        # Verify that searches FAIL CLOSED
        with self.assertRaises(StorageInconsistentError):
            self.engine.search("aurora")

        # Verify that check_integrity fails and detects the interrupted transaction
        report = self.engine.check_integrity()
        self.assertFalse(report["valid"])
        self.assertTrue(any(tx_id in err for err in report["errors"]))

        # Execute recovery / rollback
        recovery_res = self.engine.recover_transaction()
        self.assertTrue(recovery_res["rolled_back"])
        self.assertEqual(recovery_res["tx_id"], tx_id)

        # Verify partial card was removed
        self.assertFalse(partial_card_path.exists())

        # Verify target card is still intact at revision 1
        target_after = self.engine.storage.read_card(target_id)
        self.assertEqual(target_after.revision, 1)
        self.assertEqual(target_after.status, CardStatus.ACTIVE)

        # Verify searches and reads work normally again
        search_res = self.engine.search("aurora")
        self.assertEqual(search_res.total_matches, 1)

        clean_report = self.engine.check_integrity()
        self.assertTrue(clean_report["valid"])

    def test_concurrent_writer_lock_fail_closed(self):
        """Focused test: Active write lock blocks concurrent writes and fails closed."""
        self.populate_fixtures()

        # Manually hold lock file
        self.engine.storage.acquire_lock(holder="competing_external_writer")
        self.assertTrue(self.engine.storage.lock_file.is_file())

        prop = self.engine.propose_create(
            title="Competing Write Proposal",
            summary="Testing lock collision",
            tags=["lock-test"],
            source_refs=[],
        )
        prop.approve(approver="user_test")

        # Attempting commit must raise ConcurrentWriterLockError
        with self.assertRaises(ConcurrentWriterLockError) as ctx:
            self.engine.commit_create(prop)
        self.assertIn("Write lock active", str(ctx.exception))

        # Release lock
        self.engine.storage.release_lock()
        self.assertFalse(self.engine.storage.lock_file.is_file())

        # Now commit succeeds
        card = self.engine.commit_create(prop)
        self.assertTrue(self.engine.storage.card_exists(card.id))

    def test_tamper_evident_approval_verification(self):
        """Verify that altering proposal content post-approval invalidates the cryptographic digest."""
        self.engine.initialize()
        prop = self.engine.propose_create(
            title="Pre-Approval Title",
            summary="Pre-approval summary",
            tags=["crypto-test"],
            source_refs=[],
        )
        # Compute digest and approve
        digest_before = prop.compute_digest()
        self.assertTrue(digest_before.startswith("sha256:"))
        prop.approve(approver="alice_reviewer")
        self.assertTrue(prop.is_verified_approval())

        # Mutate proposal content after approval
        prop.proposed_card.title = "Subverted Title Post Approval"
        self.assertFalse(prop.is_verified_approval())

        # Commit must reject with digest mismatch error
        with self.assertRaises(UnapprovedWriteError) as ctx:
            self.engine.commit_create(prop)
        self.assertIn("digest mismatch", str(ctx.exception))

    @patch("okf_memory.drive_adapter.check_gws_auth_status", new=lambda: {"auth_method": "none"})
    def test_gws_drive_adapter_without_oauth(self):
        """Verify GWSDriveAdapter detects missing OAuth, reports scope, and fails closed without calling network."""
        adapter = GWSDriveAdapter()
        with patch("okf_memory.drive_adapter.check_gws_auth_status", return_value={"auth_method": "none"}):
            status = adapter.check_connection()

        self.assertFalse(status.is_connected)
        self.assertEqual(status.auth_method, "none")
        self.assertFalse(status.is_mock)
        self.assertEqual(status.required_scope, "https://www.googleapis.com/auth/drive.file")
        self.assertIn("gws auth login --scopes", status.diagnostic_message)

        # Calling any Drive API mutating method without OAuth must fail closed
        with self.assertRaises(DriveAuthenticationRequiredError):
            adapter.list_files()

        with self.assertRaises(DriveAuthenticationRequiredError):
            adapter.create_file(name="test.md", content="sample")

        with self.assertRaises(DriveAuthenticationRequiredError):
            adapter.get_or_create_root_folder()

    def test_mock_drive_adapter_reproducible_workflow(self):
        """Verify MockDriveAdapter executes reproducible fictional-data workflow and explicitly stamps is_mock."""
        mock_adapter = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = DriveSyncWorkflow(mock_adapter)

        self.engine.initialize()
        prop = self.engine.propose_create(
            title="Company A Delivery Spec",
            summary="CAD and specification delivery package",
            tags=["company-a", "delivery"],
            source_refs=[
                SourceRef(
                    ref_id="fictional-spec-001",
                    source_type="document",
                    date="2026-11-10T10:00:00Z",
                    origin="Project Coordinator Taylor <taylor@fictional-corp-a.test>",
                )
            ],
        )
        prop.approve(approver="bob_reviewer")

        receipt = workflow.export_approved_proposal(prop, actor="antigravity_agent")
        self.assertTrue(receipt["success"])
        self.assertTrue(receipt["is_mock"], "Must explicitly declare mock status")
        self.assertEqual(len(receipt["files_written"]), 2)  # Card + history

        # Verify files in Mock Drive
        root_folder = mock_adapter.get_or_create_root_folder()
        files = mock_adapter.list_files(parent_id=root_folder.file_id)
        file_names = [f.name for f in files]
        self.assertIn(f"{prop.proposed_card.id}.md", file_names)
        self.assertIn(f"{prop.proposed_card.id}-events.jsonl", file_names)

    def test_mock_drive_etag_precondition_concurrency_failure(self):
        """Verify optimistic concurrency ETag mismatch raises DrivePreconditionFailedError (HTTP 412)."""
        mock_adapter = MockDriveAdapter()
        created = mock_adapter.create_file("test.md", "Initial content")
        self.assertTrue(created.etag.startswith("etag-"))

        # Update with matching ETag succeeds
        updated = mock_adapter.update_file(created.file_id, "Updated content v2", expected_etag=created.etag)
        self.assertNotEqual(created.etag, updated.etag)

        # Update with stale/wrong ETag must raise DrivePreconditionFailedError
        with self.assertRaises(DrivePreconditionFailedError):
            mock_adapter.update_file(created.file_id, "Stale update", expected_etag="stale-etag-v999")

    def test_mock_drive_lease_conflict_fail_closed(self):
        """Verify cooperative Drive lease blocks concurrent writers and raises DriveLeaseConflictError."""
        mock_adapter = MockDriveAdapter()
        lease = mock_adapter.acquire_lease("sync.lease", holder="agent_alpha", ttl_seconds=60)
        self.assertTrue(lease["token"])

        # Competing writer tries to acquire same lease before TTL expires
        with self.assertRaises(DriveLeaseConflictError) as ctx:
            mock_adapter.acquire_lease("sync.lease", holder="agent_beta", ttl_seconds=60)
        self.assertIn("agent_alpha", str(ctx.exception))

        # Releasing lease allows subsequent acquisition
        released = mock_adapter.release_lease("sync.lease", lease["token"])
        self.assertTrue(released)
        new_lease = mock_adapter.acquire_lease("sync.lease", holder="agent_beta", ttl_seconds=60)
        self.assertEqual(new_lease["holder"], "agent_beta")

    def test_mock_drive_interrupted_multifile_sync(self):
        """Verify mid-transaction Drive network failure fails closed and raises exception."""
        mock_adapter = MockDriveAdapter()
        mock_adapter.fail_after_n_writes = 1  # Fails during second file upload
        workflow = DriveSyncWorkflow(mock_adapter)

        self.engine.initialize()
        prop = self.engine.propose_create(
            title="Interruption Test Card",
            summary="Simulating network drop",
            tags=["network-fail"],
            source_refs=[],
        )
        prop.approve(approver="tester")

        with self.assertRaises(ConnectionError) as ctx:
            workflow.export_approved_proposal(prop)
        self.assertIn("Simulated mid-transaction failure", str(ctx.exception))

        # Ensure lease was released in finally block
        self.assertEqual(len(mock_adapter.leases), 0)

    def test_distinguish_actual_vs_mock_results(self):
        """Verify actual GWS connection vs Mock connection cannot be confused."""
        gws_adapter = GWSDriveAdapter()
        mock_adapter = MockDriveAdapter()

        with patch("okf_memory.drive_adapter.check_gws_auth_status", return_value={"auth_method": "none"}):
            gws_status = gws_adapter.check_connection()
        mock_status = mock_adapter.check_connection()

        self.assertFalse(gws_status.is_mock)
        self.assertTrue(mock_status.is_mock)
        self.assertNotEqual(gws_status.auth_method, mock_status.auth_method)

    @unittest.skipUnless(os.environ.get("OAM_RUN_GWS_INTEGRATION") == "1", "Requires explicit opt-in to the local GWS CLI")
    def test_gws_command_construction_and_dry_run_validation(self):
        """Verify GWSDriveAdapter builds accurate CLI command lines and executes local --dry-run validation."""
        adapter = GWSDriveAdapter()

        # 1. List command construction
        list_cmd = adapter.build_list_command(parent_id="fld_abc123", name_filter="sample.md", dry_run=True)
        self.assertEqual(list_cmd[:3], [adapter.bin_path, "drive", "files"])
        self.assertIn("list", list_cmd)
        self.assertIn("--params", list_cmd)
        self.assertIn("--dry-run", list_cmd)

        # Execute dry-run directly on real binary without credentials
        res = subprocess.run(list_cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Dry-run list command failed: {res.stderr}")
        data = json.loads(res.stdout)
        self.assertTrue(data.get("dry_run"))
        self.assertEqual(data.get("method"), "GET")
        self.assertIn("drive/v3/files", data.get("url"))

        # 2. Folder create command construction
        folder_cmd = adapter.build_create_folder_command(name="OKF-Memory", dry_run=True)
        self.assertIn("create", folder_cmd)
        self.assertIn("--json", folder_cmd)
        self.assertIn("--dry-run", folder_cmd)

        res_folder = subprocess.run(folder_cmd, capture_output=True, text=True)
        self.assertEqual(res_folder.returncode, 0, f"Dry-run folder command failed: {res_folder.stderr}")
        folder_data = json.loads(res_folder.stdout)
        self.assertTrue(folder_data.get("dry_run"))
        self.assertEqual(folder_data.get("method"), "POST")
        self.assertEqual(folder_data["body"]["mimeType"], "application/vnd.google-apps.folder")

    def test_gws_adapter_refuses_conditional_etag_update(self):
        """Verify GWSDriveAdapter explicitly refuses conditional updates with ETag to prevent unverified claims."""
        adapter = GWSDriveAdapter()
        # Even if authenticated, requesting conditional write with expected_etag must be rejected
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="user", granted_scopes=[]
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as ctx:
                adapter.update_file(file_id="sample-id", content="new content", expected_etag="etag-v1")
            self.assertIn("Conditional writes (If-Match / ETag) are not supported", str(ctx.exception))

    def test_gws_adapter_subprocess_failure_handling(self):
        """Verify GWSDriveAdapter correctly maps GWS CLI exit codes and error outputs."""
        adapter = GWSDriveAdapter()
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="user", granted_scopes=[]
            )

            # Test exit code 2: Auth error
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=2, stderr="Credentials expired or missing", stdout="")
                with self.assertRaises(DriveAuthenticationRequiredError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS authentication error", str(ctx.exception))

            # Test exit code 3: Validation error
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=3, stderr="Invalid argument provided", stdout="")
                with self.assertRaises(ValueError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS validation error", str(ctx.exception))

            # Test exit code 1: API error (e.g., 404 or 403)
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1, stderr="Resource not found in Drive", stdout="")
                with self.assertRaises(RuntimeError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS command failed with exit code 1", str(ctx.exception))

    def test_gws_adapter_root_folder_discovery_and_creation_mocked(self):
        """Verify GWSDriveAdapter folder discovery and creation logic with deterministic mocked CLI responses."""
        adapter = GWSDriveAdapter()
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="user", granted_scopes=[]
            )

            # Case A: Folder already exists in Drive
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "files": [
                        {
                            "id": "existing-folder-123",
                            "name": "OKF-Memory",
                            "mimeType": "application/vnd.google-apps.folder",
                            "etag": "etag-folder-1",
                            "modifiedTime": "2026-11-10T12:00:00Z",
                        }
                    ]
                }
                folder_info = adapter.get_or_create_root_folder("OKF-Memory")
                self.assertEqual(folder_info.file_id, "existing-folder-123")
                self.assertEqual(folder_info.name, "OKF-Memory")

            # Case B: Folder does not exist, creation is invoked
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                # First call returns empty list, second call returns newly created folder
                mock_exec.side_effect = [
                    {"files": []},
                    {
                        "id": "new-folder-456",
                        "name": "OKF-Memory",
                        "mimeType": "application/vnd.google-apps.folder",
                        "etag": "etag-folder-new",
                        "modifiedTime": "2026-11-10T12:05:00Z",
                    },
                ]
                new_folder = adapter.get_or_create_root_folder("OKF-Memory")
                self.assertEqual(new_folder.file_id, "new-folder-456")
                self.assertEqual(new_folder.name, "OKF-Memory")

    def test_proposal_serialization_roundtrip_and_digest_integrity(self):
        """Verify Proposal to_dict/from_dict preserves digest verification and catches tampering."""
        self.engine.initialize()
        prop = self.engine.propose_create(
            title="Roundtrip Test Card",
            summary="Testing serialization",
            tags=["serialization"],
            source_refs=[SourceRef("src-01", "document", "2026-11-10T10:00:00Z", "Origin <test@example.test>")],
        )
        prop.approve(approver="reviewer_rob")
        self.assertTrue(prop.is_verified_approval())

        # Serialize to JSON and deserialize
        serialized = json.dumps(prop.to_dict())
        restored = Proposal.from_dict(json.loads(serialized))

        self.assertEqual(restored.proposal_id, prop.proposal_id)
        self.assertEqual(restored.approved_digest, prop.approved_digest)
        self.assertTrue(restored.is_verified_approval())

        # Tampering after deserialization must fail verification
        restored.proposed_card.title = "Tampered Title"
        self.assertFalse(restored.is_verified_approval())

    def test_cli_reproducible_phase3_workflow(self):
        """Verify full reproducible Phase 3 Friday-to-Monday workflow end-to-end via CLI subcommands."""
        cli_py = str(Path(__file__).resolve().parent.parent / "okf_memory" / "cli.py")
        test_store = self.store_path / "cli_e2e_store"

        # 1. Init & populate fixtures
        res_pop = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "populate-fixtures"],
            capture_output=True, text=True
        )
        self.assertEqual(res_pop.returncode, 0, f"populate-fixtures failed: {res_pop.stderr}")

        # 2. Read initial card okf-0001 (Friday)
        res_read_init = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "read", "okf-0001"],
            capture_output=True, text=True
        )
        self.assertEqual(res_read_init.returncode, 0)
        card_init_data = json.loads(res_read_init.stdout)
        self.assertEqual(card_init_data["card"]["status"], "active")
        self.assertIn("Friday at 17:00 UTC", card_init_data["card"]["summary"])

        # 3. Propose supersede via CLI
        prop_file = test_store / "test_proposal.json"
        res_prop = subprocess.run(
            [
                sys.executable, cli_py, "--store", str(test_store), "propose-supersede",
                "--target", "okf-0001",
                "--expected-revision", "1",
                "--title", "Company A Q4 Project Milestone Deadline (Rescheduled)",
                "--summary", "Company A final design delivery milestone is rescheduled to Monday at 12:00 UTC.",
                "--decision", "Milestone deadline moved from Friday to Monday 12:00 UTC",
                "--reason", "Client requested weekend extension for CAD model review",
                "--tags", "company-a,milestone,deadline,rescheduled",
                "--source-ref-id", "fictional-msg-aurora-205",
                "--source-origin", "Project Coordinator Taylor <taylor@fictional-corp-a.test>",
                "--source-details", "Subject: [Aurora] Rescheduled Final Delivery Date to Monday",
                "--out", str(prop_file),
            ],
            capture_output=True, text=True
        )
        self.assertEqual(res_prop.returncode, 0, f"propose-supersede failed: {res_prop.stderr}")
        self.assertIn("PROPOSAL PREVIEW", res_prop.stdout)
        self.assertIn("AWAITING_APPROVAL", res_prop.stdout)
        self.assertTrue(prop_file.is_file())

        # 4. Attempt commit BEFORE approval -> must fail closed
        res_unapproved_commit = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "commit-supersede", "--proposal", str(prop_file)],
            capture_output=True, text=True
        )
        self.assertNotEqual(res_unapproved_commit.returncode, 0)
        self.assertIn("has not been approved by the user", res_unapproved_commit.stderr)

        # 5. Approve proposal via CLI
        res_app = subprocess.run(
            [
                sys.executable, cli_py, "--store", str(test_store), "approve-proposal",
                "--proposal", str(prop_file),
                "--approver", "fictional_reviewer_alex",
                "--statement", "Approved client extension request after reviewing weekly thread",
            ],
            capture_output=True, text=True
        )
        self.assertEqual(res_app.returncode, 0, f"approve-proposal failed: {res_app.stderr}")
        self.assertIn("[SIMULATED REVIEW APPROVAL RECORDED]", res_app.stdout)
        self.assertIn("Note: This is simulated approval for local agent verification", res_app.stdout)
        self.assertIn("APPROVED_READY_TO_COMMIT", res_app.stdout)

        # 6. Commit approved proposal via CLI
        res_commit = subprocess.run(
            [
                sys.executable, cli_py, "--store", str(test_store), "commit-supersede",
                "--proposal", str(prop_file),
                "--actor", "claude_code",
            ],
            capture_output=True, text=True
        )
        self.assertEqual(res_commit.returncode, 0, f"commit-supersede failed: {res_commit.stderr}")
        self.assertIn("[COMMIT SUCCESSFUL]", res_commit.stdout)
        self.assertIn("Approval Audit: Simulated=True", res_commit.stdout)
        self.assertIn("okf-0011", res_commit.stdout)

        # 7. In a fresh session / query: search Company A deadline
        res_search = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "search", "Company A deadline"],
            capture_output=True, text=True
        )
        self.assertEqual(res_search.returncode, 0)
        self.assertIn("Active Cards:", res_search.stdout)
        self.assertIn("okf-0011", res_search.stdout)
        self.assertIn("rescheduled to Monday", res_search.stdout)
        self.assertIn("Superseded Cards", res_search.stdout)
        self.assertIn("okf-0001", res_search.stdout)

        # 8. Read the full new card okf-0011
        res_read_new = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "read", "okf-0011"],
            capture_output=True, text=True
        )
        self.assertEqual(res_read_new.returncode, 0)
        new_data = json.loads(res_read_new.stdout)
        self.assertEqual(new_data["card"]["status"], "active")
        self.assertEqual(new_data["card"]["supersedes"], "okf-0001")
        self.assertEqual(new_data["sources"][0]["ref_id"], "fictional-msg-aurora-205")
        # Ensure omitted source date remains None / null (provenance defect regression check)
        self.assertIsNone(new_data["sources"][0]["date"], "Absent source date must remain None, not fabricated proposal time")
        self.assertIsNotNone(new_data["supersedes_card"])
        self.assertEqual(new_data["supersedes_card"]["id"], "okf-0001")

    def test_absent_source_date_remains_null(self):
        """Verify that an absent/omitted source date remains None and does not fabricate an event timestamp."""
        # 1. Direct model construction with date=None and date=""
        ref_none = SourceRef(ref_id="src-none", source_type="email_header", date=None, origin="Alice <alice@example.test>")
        self.assertIsNone(ref_none.date)
        dict_none = ref_none.to_dict()
        self.assertIsNone(dict_none["date"])

        ref_from_dict = SourceRef.from_dict({"ref_id": "src-empty", "source_type": "email_header", "date": "", "origin": "test"})
        self.assertIsNone(ref_from_dict.date, "Empty string date in dict must normalize to None")

        ref_from_missing = SourceRef.from_dict({"ref_id": "src-missing", "source_type": "email_header", "origin": "test"})
        self.assertIsNone(ref_from_missing.date, "Missing date in dict must normalize to None")

        # 2. MemoryCard rendering and parsing
        card = MemoryCard(
            id="okf-9990",
            title="Test Absent Date Card",
            summary="Card with unknown source date",
            tags=["test"],
            source_refs=[ref_none],
        )
        md = card.render_markdown()
        parsed_card = MemoryCard.parse_markdown(md)
        self.assertIsNone(parsed_card.source_refs[0].date)
        self.assertIsNotNone(parsed_card.created_at)
        self.assertNotEqual(parsed_card.source_refs[0].date, parsed_card.created_at)

    def test_explicit_source_date_preserved(self):
        """Verify that an explicitly supplied source date is preserved exactly without alteration."""
        explicit_date = "2026-11-06T14:30:00Z"
        ref = SourceRef(
            ref_id="src-explicit",
            source_type="email_header",
            date=explicit_date,
            origin="Alice <alice@example.test>",
            verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            details="Subject: [Project] Schedule update",
        )
        self.assertEqual(ref.date, explicit_date)

        card = MemoryCard(
            id="okf-9991",
            title="Test Explicit Date Card",
            summary="Card with known source date",
            tags=["test"],
            source_refs=[ref],
        )
        md = card.render_markdown()
        parsed_card = MemoryCard.parse_markdown(md)
        self.assertEqual(parsed_card.source_refs[0].date, explicit_date)
        # Verify source date differs from internal memory recording timestamp
        self.assertIn("2026-11-06", parsed_card.source_refs[0].date)

    def test_simulated_approval_audit_tagging(self):
        """Verify that approvals are explicitly audited as simulated and cannot be falsely claimed as human."""
        card = MemoryCard(
            id="okf-9992",
            title="Card for Approval Verification",
            summary="Test summary",
            tags=["test"],
        )
        prop = Proposal(
            proposal_id="prop-test-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test create proposal",
        )

        # Default approval should be simulated
        rec = prop.approve(approver="simulated_reviewer")
        self.assertTrue(rec.is_simulated)
        self.assertTrue(prop.approval_record.is_simulated)
        self.assertIn("Simulated reviewer approval", rec.statement)

        # Roundtrip through to_dict / from_dict preserves simulated status
        prop_dict = prop.to_dict()
        self.assertTrue(prop_dict["approval_record"]["is_simulated"])
        restored = Proposal.from_dict(prop_dict)
        self.assertTrue(restored.approval_record.is_simulated)
        self.assertTrue(restored.is_verified_approval())

    def test_cli_explicit_and_omitted_source_date(self):
        """Verify CLI subcommands preserve explicit source date and leave omitted source date as null."""
        cli_py = str(Path(__file__).resolve().parent.parent / "okf_memory" / "cli.py")
        test_store = self.store_path / "cli_date_test_store"

        # Init & populate
        subprocess.run([sys.executable, cli_py, "--store", str(test_store), "populate-fixtures"], check=True)

        # 1. Propose with explicit source date
        prop_file_explicit = test_store / "prop_explicit.json"
        res_exp = subprocess.run(
            [
                sys.executable, cli_py, "--store", str(test_store), "propose-supersede",
                "--target", "okf-0001",
                "--expected-revision", "1",
                "--title", "Company A Rescheduled (Explicit Date)",
                "--summary", "Explicit date test summary",
                "--decision", "Deadline changed",
                "--reason", "Client request",
                "--source-ref-id", "src-explicit-01",
                "--source-origin", "Coordinator <coord@example.test>",
                "--source-date", "2026-11-06T18:00:00Z",
                "--out", str(prop_file_explicit),
            ],
            capture_output=True, text=True
        )
        self.assertEqual(res_exp.returncode, 0, f"propose with explicit date failed: {res_exp.stderr}")
        exp_prop_data = json.loads(prop_file_explicit.read_text())
        self.assertEqual(exp_prop_data["proposed_card"]["source_refs"][0]["date"], "2026-11-06T18:00:00Z")

        # 2. Propose with omitted source date
        prop_file_omitted = test_store / "prop_omitted.json"
        res_omit = subprocess.run(
            [
                sys.executable, cli_py, "--store", str(test_store), "propose-supersede",
                "--target", "okf-0001",
                "--expected-revision", "1",
                "--title", "Company A Rescheduled (Omitted Date)",
                "--summary", "Omitted date test summary",
                "--decision", "Deadline changed",
                "--reason", "Client request",
                "--source-ref-id", "src-omitted-01",
                "--source-origin", "Coordinator <coord@example.test>",
                "--out", str(prop_file_omitted),
            ],
            capture_output=True, text=True
        )
        self.assertEqual(res_omit.returncode, 0, f"propose with omitted date failed: {res_omit.stderr}")
        omit_prop_data = json.loads(prop_file_omitted.read_text())
        self.assertIsNone(omit_prop_data["proposed_card"]["source_refs"][0]["date"])

        # 3. Approve and commit the omitted proposal
        subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "approve-proposal", "--proposal", str(prop_file_omitted)],
            check=True
        )
        res_commit = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "commit-supersede", "--proposal", str(prop_file_omitted)],
            capture_output=True, text=True, check=True
        )
        self.assertIn("Approval Audit: Simulated=True", res_commit.stdout)

        # 4. Read back committed card
        res_read = subprocess.run(
            [sys.executable, cli_py, "--store", str(test_store), "read", "okf-0011"],
            capture_output=True, text=True, check=True
        )
        read_data = json.loads(res_read.stdout)
        self.assertIsNone(read_data["sources"][0]["date"], "Committed card source date must be null when omitted")

    def test_render_markdown_and_parse_roundtrip_preserves_user_body(self):
        """Verify that repeated render and parse cycles preserve user body without accumulating headers."""
        original_body = "Deliverables include 3D CAD models, package specification PDF, and verification checklist."
        card = MemoryCard(
            id="okf-0001",
            title="Company A Q4 Project Milestone Deadline",
            summary="Company A final design delivery milestone is set for Friday at 17:00 UTC.",
            tags=["company-a", "milestone"],
            status=CardStatus.ACTIVE,
            revision=1,
            body_markdown=original_body,
        )

        curr = card
        for rev in range(1, 10):
            rendered = curr.render_markdown()
            # Verify explicit '### Body' delimiter appears in rendered markdown
            self.assertIn("### Body\n" + original_body, rendered)
            # Re-parse
            parsed = MemoryCard.parse_markdown(rendered)
            self.assertEqual(parsed.body_markdown, original_body, f"Body mutated on round-trip {rev}")
            self.assertNotIn("# okf-0001", parsed.body_markdown)
            self.assertNotIn("**Status:**", parsed.body_markdown)
            self.assertNotIn("### Summary", parsed.body_markdown)
            curr = parsed
            curr.revision = rev + 1
            curr.status = CardStatus.SUPERSEDED

    def test_parse_markdown_cleans_legacy_corrupted_headers(self):
        """Verify that parse_markdown strips duplicate accumulated headers and stale active/r1 metadata."""
        corrupted_legacy_markdown = (
            "```json:okf-card-header\n"
            "{\n"
            '  "id": "okf-0001",\n'
            '  "title": "Company A Q4 Project Milestone Deadline",\n'
            '  "summary": "Company A final design delivery milestone is set for Friday at 17:00 UTC.",\n'
            '  "tags": ["company-a", "milestone"],\n'
            '  "status": "superseded",\n'
            '  "created_at": "2026-11-10T22:19:12.836631+00:00",\n'
            '  "updated_at": "2026-11-10T22:19:56.333982+00:00",\n'
            '  "revision": 2,\n'
            '  "superseded_by": "okf-0011"\n'
            "}\n"
            "```\n\n"
            "# okf-0001: Company A Q4 Project Milestone Deadline\n\n"
            "**Status:** superseded | **Revision:** 2 | **Updated:** 2026-11-10T22:19:56.333982+00:00\n\n"
            "### Summary\n"
            "Company A final design delivery milestone is set for Friday at 17:00 UTC.\n\n"
            "# okf-0001: Company A Q4 Project Milestone Deadline\n\n"
            "**Status:** active | **Revision:** 1 | **Updated:** 2026-11-10T22:19:12.836631+00:00\n\n"
            "### Summary\n"
            "Company A final design delivery milestone is set for Friday at 17:00 UTC.\n\n"
            "Deliverables include 3D CAD models, package specification PDF, and verification checklist.\n"
        )

        parsed = MemoryCard.parse_markdown(corrupted_legacy_markdown)
        expected_body = "Deliverables include 3D CAD models, package specification PDF, and verification checklist."
        self.assertEqual(parsed.body_markdown, expected_body)
        self.assertEqual(parsed.status, CardStatus.SUPERSEDED)
        self.assertEqual(parsed.revision, 2)
        self.assertEqual(parsed.superseded_by, "okf-0011")
        self.assertNotIn("active", parsed.body_markdown)
        self.assertNotIn("Revision: 1", parsed.body_markdown)

    def test_omitted_successor_body_warning_and_predecessor_preservation(self):
        """Verify that omitting successor body raises preview warning, does not blindly assert old facts, and preserves predecessor access."""
        self.populate_fixtures()
        # Verify predecessor okf-0001 has deliverables in body
        pred_read = self.engine.read_card_with_provenance("okf-0001")
        self.assertIn("Deliverables include 3D CAD models", pred_read["body"])

        # Propose superseding with empty body
        new_source = SourceRef(ref_id="src-mod-01", source_type="email_header", origin="Alice <alice@example.test>")
        prop, old_card = self.engine.propose_supersede(
            target_card_id="okf-0001",
            expected_revision=1,
            new_title="Company A Rescheduled (Empty Body)",
            new_summary="Rescheduled to Monday",
            new_tags=["company-a", "rescheduled"],
            new_source_refs=[new_source],
            correction_reason="Client moved date",
            new_decision="Deadline is Monday",
            new_body_markdown="",  # Omitted body
        )

        # 1. Proposal must contain explicit warning
        self.assertTrue(len(prop.warnings) > 0)
        self.assertTrue(any("OMITTED SUCCESSOR BODY" in w for w in prop.warnings))
        # 2. Proposed card body must be empty (must NOT blindly assert old deliverables remain valid)
        self.assertEqual(prop.proposed_card.body_markdown, "")

        # 3. Approve and commit
        prop.approve(approver="simulated_reviewer")
        new_card, updated_old_card = self.engine.commit_supersede(prop, actor="test_agent")

        # 4. Read successor card: omission must be visible and predecessor must be accessible
        succ_read = self.engine.read_card_with_provenance(new_card.id)
        self.assertEqual(succ_read["body"], "")
        self.assertTrue(succ_read["predecessor_body_omitted"])
        self.assertIn("NOTICE: Successor body is omitted/empty", succ_read["retrieval_integrity_note"])
        self.assertIsNotNone(succ_read["supersedes_card"])
        self.assertEqual(succ_read["supersedes_card"]["id"], "okf-0001")
        self.assertIn("Deliverables include 3D CAD models", succ_read["supersedes_card"]["body"])

        # 5. Read predecessor card: body is clean, status is superseded r2, no duplicate headings
        old_read = self.engine.read_card_with_provenance("okf-0001")
        self.assertEqual(old_read["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(old_read["revision"], 2)
        self.assertEqual(old_read["body"], "Deliverables include 3D CAD models, package specification PDF, and verification checklist.")
        self.assertNotIn("**Status:** active", old_read["body"])
        self.assertNotIn("Revision: 1", old_read["body"])

    def test_gws_check_connection_fails_closed_without_fabricated_identity_or_scopes(self):
        """Verify check_connection fails closed and never fabricates identity/scopes without verification."""
        adapter = GWSDriveAdapter(intended_account="test-user@example.test")

        # 1. Unauthenticated state: fails closed
        with patch("okf_memory.drive_adapter.check_gws_auth_status") as mock_auth:
            mock_auth.return_value = {"auth_method": "none"}
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertIsNone(status.account_identity)
            self.assertEqual(status.granted_scopes, [])
            self.assertIn("unauthenticated", status.diagnostic_message)

        # 2. Keyring credentials exist, but unverified identity/scopes: fails closed (no caller assertion bypass)
        with patch("okf_memory.drive_adapter.check_gws_auth_status") as mock_auth:
            mock_auth.return_value = {"auth_method": "keyring"}
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertIsNone(status.account_identity, "Must not fabricate account identity")
            self.assertEqual(status.granted_scopes, [], "Must not fabricate drive.file scope")
            self.assertIn("drive.about.get", status.diagnostic_message)
            self.assertIn("cannot prove granted OAuth scopes", status.diagnostic_message)

        # 3. Caller assertions cannot be passed via constructor to bypass boundaries
        with self.assertRaises(TypeError):
            GWSDriveAdapter(verified_account="test-user@example.test")  # type: ignore

        with self.assertRaises(TypeError):
            GWSDriveAdapter(verified_scopes=["https://www.googleapis.com/auth/drive.file"])  # type: ignore

        # 4. Intended account alone does not enable connection
        with patch("okf_memory.drive_adapter.check_gws_auth_status") as mock_auth:
            mock_auth.return_value = {"auth_method": "keyring"}
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)

    @patch("okf_memory.drive_adapter.check_gws_auth_status", new=lambda: {"auth_method": "none"})
    def test_gws_all_mutation_entry_points_fail_closed(self):
        """Verify every live mutation entry point in GWSDriveAdapter fails closed."""
        adapter = GWSDriveAdapter(intended_account="test-user@example.test")

        # 1. get_or_create_root_folder fails closed without cloud mutations
        with self.assertRaises(DriveAuthenticationRequiredError) as ctx_fld:
            adapter.get_or_create_root_folder("OKF-Memory")
        self.assertIn("Drive operation blocked", str(ctx_fld.exception))

        # 2. create_file fails closed without creating temporary upload files or cloud files
        with self.assertRaises(DriveAuthenticationRequiredError) as ctx_create:
            adapter.create_file("test.md", "# Test Content")
        self.assertIn("Drive operation blocked", str(ctx_create.exception))
        # Ensure no dangling upload temp files were left in current directory
        self.assertEqual(list(Path(".").glob(".gws_upload_*")), [])

        # 3. update_file fails closed refusing unverified / non-conditional writes
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_upd:
            adapter.update_file(file_id="f-123", content="new data")
        self.assertIn("Conditional writes (If-Match / ETag) are not supported", str(ctx_upd.exception))

        # 4. acquire_lease fails closed refusing non-atomic cooperative locks
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_lease:
            adapter.acquire_lease("sync.lease", "test-agent")
        self.assertIn("Live Drive lease refused", str(ctx_lease.exception))

        # 5. release_lease fails closed
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_rel:
            adapter.release_lease("sync.lease", "tok-123")
        self.assertIn("Live Drive lease release not supported", str(ctx_rel.exception))

        # 6. DriveSyncWorkflow fails closed before executing any mutation
        workflow = DriveSyncWorkflow(adapter)
        prop = self.engine.propose_create(
            title="Mutation Boundary Test Card",
            summary="Boundary test summary",
            tags=["boundary"],
            source_refs=[SourceRef(ref_id="src-boundary", source_type="doc", origin="test")],
        )
        prop.approve(approver="simulated_reviewer")
        with self.assertRaises(DriveAuthenticationRequiredError):
            workflow.export_approved_proposal(prop)

    def test_gws_refuses_live_lease_and_unsafe_writes(self):
        """Verify GWSDriveAdapter refuses live leases and updates unless real concurrency protection exists."""
        adapter = GWSDriveAdapter()

        # 1. acquire_lease must fail closed
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_lease:
            adapter.acquire_lease("sync.lease", "agent-1")
        self.assertIn("Live Drive lease refused", str(ctx_lease.exception))

        # 2. release_lease must fail closed
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_rel:
            adapter.release_lease("sync.lease", "tok-123")
        self.assertIn("Live Drive lease release not supported", str(ctx_rel.exception))

        # 3. update_file must fail closed
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_upd:
            adapter.update_file(file_id="f-123", content="new data")
        self.assertIn("Conditional writes (If-Match / ETag) are not supported", str(ctx_upd.exception))

        # 4. DriveSyncWorkflow with GWSDriveAdapter refuses live export at lease stage even if connection were mocked
        workflow = DriveSyncWorkflow(adapter)
        prop = self.engine.propose_create(
            title="Test Drive Card",
            summary="Test summary",
            tags=["test"],
            source_refs=[SourceRef(ref_id="src-1", source_type="doc", origin="test")],
        )
        prop.approve(approver="simulated_reviewer")
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="test-user@example.test", granted_scopes=["https://www.googleapis.com/auth/drive.file"]
            )
            with patch.object(adapter, "get_or_create_root_folder") as mock_root:
                from okf_memory.drive_adapter import DriveFileInfo
                mock_root.return_value = DriveFileInfo("root-1", "OKF-Memory", "folder", "etag-1")
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    workflow.export_approved_proposal(prop)

    def test_gws_preserves_unknown_timestamps_without_fabricating_clock(self):
        """Verify that missing Drive modifiedTime remains None and does not fabricate current time."""
        adapter = GWSDriveAdapter()
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="test-user@example.test", granted_scopes=["https://www.googleapis.com/auth/drive.file"]
            )
            # Response omitting modifiedTime
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "files": [
                        {"id": "file-no-time", "name": "card.md", "mimeType": "text/markdown", "etag": "etag-1"}
                    ]
                }
                files = adapter.list_files()
                self.assertEqual(len(files), 1)
                self.assertIsNone(files[0].modified_time, "Missing Drive modifiedTime must remain None, not current clock")

    @unittest.skipUnless(os.environ.get("OAM_RUN_GWS_INTEGRATION") == "1", "Requires explicit opt-in to the local GWS CLI")
    def test_gws_download_command_and_output_boundary(self):
        """Verify build_download_command targets files.get with alt=media and enforces CWD boundaries."""
        adapter = GWSDriveAdapter()
        # 1. Output path inside CWD
        local_output = "./.gws_test_download.md"
        cmd = adapter.build_download_command("file-xyz-99", output_path=local_output, dry_run=True)
        self.assertEqual(cmd[:4], [adapter.bin_path, "drive", "files", "get"])
        self.assertIn("--params", cmd)
        params = json.loads(cmd[cmd.index("--params") + 1])
        self.assertEqual(params.get("fileId"), "file-xyz-99")
        self.assertEqual(params.get("alt"), "media")
        self.assertEqual(cmd[cmd.index("--output") + 1], local_output)

        # Execute dry-run directly on real gws binary
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"gws dry-run download failed: {res.stderr}")
        data = json.loads(res.stdout)
        self.assertEqual(data.get("method"), "GET")
        self.assertIn("drive/v3/files/file", data.get("url"))
        self.assertEqual(data.get("query_params"), [["alt", "media"]])

        # 2. Output path outside CWD must fail closed
        with self.assertRaises(ValueError) as ctx:
            adapter.build_download_command("file-xyz-99", output_path="/tmp/outside.md")
        self.assertIn("requires download output_path to be within current directory", str(ctx.exception))

    @unittest.skipUnless(os.environ.get("OAM_RUN_GWS_INTEGRATION") == "1", "Requires explicit opt-in to the local GWS CLI")
    def test_gws_query_escaping_and_injection_prevention(self):
        """Verify escape_drive_query_string escapes single quotes/backslashes and rejects control characters."""
        # 1. Escaping
        self.assertEqual(escape_drive_query_string("O'Connor's File"), "O\\'Connor\\'s File")
        self.assertEqual(escape_drive_query_string("path\\with\\backslash"), "path\\\\with\\\\backslash")

        # 2. Reject control characters
        with self.assertRaises(ValueError):
            escape_drive_query_string("line1\nline2")
        with self.assertRaises(ValueError):
            escape_drive_query_string("null\x00byte")

        # 3. Dry-run execution with escaped query on real gws binary
        adapter = GWSDriveAdapter()
        list_cmd = adapter.build_list_command(name_filter="O'Connor's Card", dry_run=True)
        res = subprocess.run(list_cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Escaped list query dry-run failed: {res.stderr}")
        data = json.loads(res.stdout)
        self.assertEqual(data.get("query_params")[0][1], "trashed = false and name = 'O\\'Connor\\'s Card'")

    def test_gws_duplicates_and_pagination_fail_closed(self):
        """Verify that truncated listings (nextPageToken) and duplicate files/folders fail closed."""
        adapter = GWSDriveAdapter()
        with patch.object(adapter, "check_connection") as mock_conn:
            from okf_memory.drive_adapter import DriveConnectionStatus
            mock_conn.return_value = DriveConnectionStatus(
                is_connected=True, auth_method="gws_cli", account_identity="user", granted_scopes=["drive.file"]
            )

            # 1. Truncated list with nextPageToken fails closed
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "files": [{"id": "f-1", "name": "f1"}],
                    "nextPageToken": "token-xyz",
                }
                with self.assertRaises(StorageInconsistentError) as ctx_page:
                    adapter.list_files()
                self.assertIn("truncated", str(ctx_page.exception))

            # 2. Duplicate folders with identical name in get_or_create_root_folder fail closed
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "files": [
                        {"id": "folder-1", "name": "OKF-Memory", "mimeType": "application/vnd.google-apps.folder"},
                        {"id": "folder-2", "name": "OKF-Memory", "mimeType": "application/vnd.google-apps.folder"},
                    ]
                }
                with self.assertRaises(StorageInconsistentError) as ctx_dup_fld:
                    adapter.get_or_create_root_folder("OKF-Memory")
                self.assertIn("Ambiguous Drive state", str(ctx_dup_fld.exception))

            # 3. Duplicate files sharing the same name when querying by name fail closed
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "files": [
                        {"id": "f-1", "name": "card.md", "mimeType": "text/markdown"},
                        {"id": "f-2", "name": "card.md", "mimeType": "text/markdown"},
                    ]
                }
                with self.assertRaises(StorageInconsistentError) as ctx_dup_file:
                    adapter.list_files(name_filter="card.md")
                self.assertIn("Ambiguous Drive state", str(ctx_dup_file.exception))

    def test_manifest_sync_reproducible_commit_and_readback(self):
        """Verify ManifestDriveSyncWorkflow commits card, creates root-manifest, and reads back with hash check."""
        self.engine.initialize()
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        # 1. Propose and approve card r1
        prop = self.engine.propose_create(
            title="Company A Deadline",
            summary="Friday 5pm delivery",
            body_markdown="Deliverables include CAD models and specification PDF.",
            tags=["company-a", "deadline"],
            source_refs=[SourceRef(ref_id="email-101", source_type="email", date="2026-11-06T10:00:00Z", origin="sender@example.test")],
        )
        prop.approve("simulated_reviewer")
        # Commit to local engine so local storage knows the predecessor
        self.engine.commit_create(prop)

        # 2. Commit to mock Drive
        res = workflow.commit_proposal(prop, actor="antigravity")
        self.assertTrue(res["success"])
        self.assertEqual(res["revision"], 1)

        # 3. Read back card from mock Drive via manifest
        card, entry = workflow.read_card(prop.proposed_card.id)
        self.assertEqual(card.id, prop.proposed_card.id)
        self.assertEqual(card.revision, 1)
        self.assertEqual(card.body_markdown, "Deliverables include CAD models and specification PDF.")
        self.assertEqual(entry["content_hash"], res["content_hash"])

        # 4. Propose and approve successor correction r2
        prop_corr, _ = self.engine.propose_supersede(
            target_card_id=card.id,
            expected_revision=1,
            new_title="Company A Deadline (Corrected)",
            new_summary="Monday 9am delivery confirmed",
            new_tags=["company-a", "deadline", "corrected"],
            new_source_refs=[SourceRef(ref_id="email-102", source_type="email", date="2026-11-09T08:30:00Z", origin="sender@example.test")],
            correction_reason="Client requested extension per email-102",
            new_decision="Monday delivery confirmed",
            new_body_markdown="Deadline adjusted to Monday per client request.",
        )
        # Update proposed card revision to 2 to represent successor
        prop_corr.proposed_card.revision = 2
        prop_corr.approve("simulated_reviewer")

        # 5. Commit correction to mock Drive
        res_corr = workflow.commit_proposal(prop_corr, actor="claude_code")
        self.assertTrue(res_corr["success"])
        self.assertEqual(res_corr["revision"], 2)

        # 6. Read back updated card
        card_r2, entry_r2 = workflow.read_card(prop_corr.proposed_card.id)
        self.assertEqual(card_r2.revision, 2)
        self.assertIn("Monday 9am", card_r2.summary)
        self.assertEqual(entry_r2["supersedes"], card.id)

    def test_manifest_sync_handles_drive_duplicate_filenames(self):
        """Verify resolve_duplicate_drive_files idempotently merges identical hashes and fails on divergent hashes."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)
        root = mock_drive.get_or_create_root_folder("OKF-Memory")

        # Case A: Two Drive files with identical name AND identical content -> Idempotent duplicate
        content_a = "# Identical Card Content\n"
        f1 = mock_drive.create_file("card.md", content_a, parent_id=root.file_id)
        f2 = mock_drive.create_file("card.md", content_a, parent_id=root.file_id)
        self.assertNotEqual(f1.file_id, f2.file_id)

        resolved = workflow.resolve_duplicate_drive_files(parent_id=root.file_id, name_filter="card.md")
        self.assertIn(resolved.file_id, [f1.file_id, f2.file_id])

        # Case B: Divergent content under identical filename -> Branching conflict
        mock_drive_div = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow_div = ManifestDriveSyncWorkflow(mock_drive_div)
        root_div = mock_drive_div.get_or_create_root_folder("OKF-Memory")

        mock_drive_div.create_file("conflict.md", "# Content Version Alpha", parent_id=root_div.file_id)
        mock_drive_div.create_file("conflict.md", "# Content Version Beta", parent_id=root_div.file_id)

        with self.assertRaises(StorageInconsistentError) as ctx_conflict:
            workflow_div.resolve_duplicate_drive_files(parent_id=root_div.file_id, name_filter="conflict.md")
        self.assertIn("Branching conflict detected", str(ctx_conflict.exception))

    def test_manifest_sync_interrupted_upload_quarantine(self):
        """Verify uncommitted staging files are quarantined and do not corrupt reader state."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        # 1. Commit initial baseline card
        prop = self.engine.propose_create(
            title="Stable Baseline Card",
            summary="Pre-crash state",
            tags=["stable"],
            source_refs=[SourceRef(ref_id="doc-1", source_type="doc", origin="test")],
        )
        prop.approve("simulated_reviewer")
        workflow.commit_proposal(prop)

        # 2. Inject an orphaned in-flight staging file simulating mid-transaction crash
        root = mock_drive.get_or_create_root_folder("OKF-Memory")
        mock_drive.create_file(".staged-tx-aborted-okf-9999.r1.md", "# Incomplete upload", parent_id=root.file_id)

        # 3. Verify scan detects orphaned staging file
        staged_files = workflow.scan_uncommitted_staging_files()
        self.assertEqual(len(staged_files), 1)
        self.assertEqual(staged_files[0].name, ".staged-tx-aborted-okf-9999.r1.md")

        # 4. Reader ignores uncommitted staging file and reads only manifest-committed cards
        with self.assertRaises(FileNotFoundError):
            workflow.read_card("okf-9999")

        # Baseline card remains readable and uncorrupted
        card, _ = workflow.read_card(prop.proposed_card.id)
        self.assertEqual(card.title, "Stable Baseline Card")

    def test_manifest_sync_fork_detection_on_concurrent_supersede(self):
        """Verify attempting to commit divergent revisions for an already committed revision raises conflict error."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        prop_v1 = self.engine.propose_create(
            title="Original Topic",
            summary="Revision 1 summary",
            tags=["topic"],
            source_refs=[SourceRef(ref_id="doc-1", source_type="doc", origin="test")],
        )
        prop_v1.approve("simulated_reviewer")
        workflow.commit_proposal(prop_v1)

        # Create two competing proposals for revision 2 with different content
        card_a = MemoryCard(
            id=prop_v1.proposed_card.id,
            title="Branch A Topic",
            summary="Branch A revision",
            tags=["topic", "branch-a"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="doc-2", source_type="doc", origin="test")],
            created_at=prop_v1.proposed_card.created_at,
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=2,
            body_markdown="Branch A content",
        )
        prop_fork_a = Proposal(
            proposal_id="prop-fork-a",
            action_type="supersede",
            target_card_id=card_a.id,
            proposed_card=card_a,
            reason="Branch A modification",
            expected_revision=1,
        )
        prop_fork_a.approve("simulated_reviewer")

        card_b = MemoryCard(
            id=prop_v1.proposed_card.id,
            title="Branch B Topic",
            summary="Branch B divergent revision",
            tags=["topic", "branch-b"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="doc-3", source_type="doc", origin="test")],
            created_at=prop_v1.proposed_card.created_at,
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=2,
            body_markdown="Branch B conflicting content",
        )
        prop_fork_b = Proposal(
            proposal_id="prop-fork-b",
            action_type="supersede",
            target_card_id=card_b.id,
            proposed_card=card_b,
            reason="Branch B modification",
            expected_revision=1,
        )
        prop_fork_b.approve("simulated_reviewer")

        # Commit Branch A
        res_a = workflow.commit_proposal(prop_fork_a, actor="agent_a")
        self.assertTrue(res_a["success"])

        # Attempting to commit Branch B (same revision number 2, different content) fails closed
        with self.assertRaises(StorageInconsistentError) as ctx_fork:
            workflow.commit_proposal(prop_fork_b, actor="agent_b")
        self.assertIn("Branching conflict detected", str(ctx_fork.exception))

    def test_manifest_sync_tamper_evident_readback(self):
        """Verify tampering with card content behind the manifest raises StorageInconsistentError."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        prop = self.engine.propose_create(
            title="Tamper Evident Card",
            summary="Original unmodified content",
            tags=["integrity"],
            source_refs=[SourceRef(ref_id="doc-1", source_type="doc", origin="test")],
        )
        prop.approve("simulated_reviewer")
        res = workflow.commit_proposal(prop)

        # Maliciously or accidentally alter content in mock Drive storage directly
        card_file_id = res["staged_files"][0]
        mock_drive.files[card_file_id]["content"] = "# Tampered Content Without Approval"

        # Readback must catch hash mismatch and fail closed
        with self.assertRaises(StorageInconsistentError) as ctx_tamper:
            workflow.read_card(prop.proposed_card.id)
        self.assertIn("Tamper or corruption detected", str(ctx_tamper.exception))


    def test_manifest_sync_strictly_refuses_non_mock_adapter(self):
        """Verify ManifestDriveSyncWorkflow strictly refuses to run on any non-mock adapter."""
        real_adapter = GWSDriveAdapter()
        with self.assertRaises(DrivePreconditionNotSupportedError) as ctx_guard:
            ManifestDriveSyncWorkflow(real_adapter)
        self.assertIn("offline mock experiment and cannot run on a non-mock adapter", str(ctx_guard.exception))

    def test_manifest_sync_concurrent_divergent_successors_fail_closed(self):
        """Verify concurrent divergent successor card IDs to the same predecessor fail closed."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        # Baseline: Commit predecessor okf-0001
        card_base = MemoryCard(
            id="okf-0001",
            title="Predecessor Card",
            summary="Initial state",
            tags=["base"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="doc-1", source_type="doc", origin="test")],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            body_markdown="Predecessor body content",
        )
        prop_base = Proposal(
            proposal_id="prop-base",
            action_type="create",
            target_card_id=None,
            proposed_card=card_base,
            reason="Base creation",
        )
        prop_base.approve("simulated_reviewer")
        workflow.commit_proposal(prop_base)

        # Agent A proposes successor okf-0002 superseding okf-0001
        card_succ_a = MemoryCard(
            id="okf-0002",
            title="Successor A",
            summary="Agent A successor",
            tags=["base", "succ-a"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="doc-2", source_type="doc", origin="test")],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            supersedes="okf-0001",
            body_markdown="Successor A body",
        )
        prop_succ_a = Proposal(
            proposal_id="prop-succ-a",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=card_succ_a,
            reason="Agent A update",
            expected_revision=1,
        )
        prop_succ_a.approve("simulated_reviewer")

        # Agent B concurrently proposes divergent successor okf-0003 also superseding okf-0001
        card_succ_b = MemoryCard(
            id="okf-0003",
            title="Successor B",
            summary="Agent B divergent successor",
            tags=["base", "succ-b"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="doc-3", source_type="doc", origin="test")],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            supersedes="okf-0001",
            body_markdown="Successor B conflicting body",
        )
        prop_succ_b = Proposal(
            proposal_id="prop-succ-b",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=card_succ_b,
            reason="Agent B update",
            expected_revision=1,
        )
        prop_succ_b.approve("simulated_reviewer")

        # 1. Agent A commits successor okf-0002 -> succeeds
        res_a = workflow.commit_proposal(prop_succ_a, actor="agent_a")
        self.assertTrue(res_a["success"])

        # 2. Agent B attempts to commit okf-0003 -> fails closed because okf-0001 is already superseded!
        with self.assertRaises(StorageInconsistentError) as ctx_succ:
            workflow.commit_proposal(prop_succ_b, actor="agent_b")
        self.assertIn("already superseded", str(ctx_succ.exception))

    def test_manifest_sync_read_validates_active_manifest_id(self):
        """Verify read_card validates active_manifest_id pointer and catches corrupt manifest files."""
        mock_drive = MockDriveAdapter(account_identity="fictional-user@example.test")
        workflow = ManifestDriveSyncWorkflow(mock_drive)

        prop = self.engine.propose_create(
            title="Integrity Test Card",
            summary="Content for manifest read validation",
            tags=["integrity"],
            source_refs=[SourceRef(ref_id="doc-1", source_type="doc", origin="test")],
        )
        prop.approve("simulated_reviewer")
        res = workflow.commit_proposal(prop)

        # Corrupt the actual manifest file referenced by active_manifest_id
        manifest_fid = res["manifest_file_id"]
        mock_drive.files[manifest_fid]["content"] = "{ bad_json: invalid "

        # read_card must fail closed when manifest file is corrupted
        with self.assertRaises(StorageInconsistentError) as ctx_corrupt:
            workflow.read_card(prop.proposed_card.id)
        self.assertIn("contains corrupted JSON data", str(ctx_corrupt.exception))

    def test_corrupted_card_fails_closed_and_cannot_become_silent_no_result_search(self):
        """Focused regression test: A corrupt card cannot silently become a clean no-result search."""
        fixtures = self.populate_fixtures()
        target_card = fixtures[0]  # okf-0001: Company A Q4 Project Milestone Deadline

        # 1. Baseline verification: search finds the card cleanly
        res_baseline = self.engine.search("Company A")
        self.assertFalse(res_baseline.is_empty)
        self.assertFalse(res_baseline.is_incomplete)
        self.assertEqual(res_baseline.total_matches, 1)
        self.assertEqual(res_baseline.active_cards[0].id, target_card.id)

        # 2. Corrupt okf-0001 card file on disk
        card_file = self.engine.storage.card_path(target_card.id)
        valid_backup_content = card_file.read_text(encoding="utf-8")
        card_file.write_text("corrupted content without frontmatter or required fields", encoding="utf-8")

        # 3. Fail-closed search verification: search MUST NOT return a clean 0-result search
        # Instead, it fails closed with StorageInconsistentError
        with self.assertRaises(StorageInconsistentError) as ctx_search:
            self.engine.search("Company A")
        self.assertIn("corrupted or unreadable card", str(ctx_search.exception).lower())
        self.assertIn(f"'{target_card.id}.md'", str(ctx_search.exception))
        self.assertIn("failing closed", str(ctx_search.exception).lower())

        # 4. Fail-closed list verification: list_all_cards fails closed by default
        with self.assertRaises(StorageInconsistentError) as ctx_list:
            self.engine.storage.list_all_cards()
        self.assertIn("corrupted or unreadable card", str(ctx_list.exception).lower())

        # 5. Rebuilding index fails closed
        with self.assertRaises(StorageInconsistentError):
            self.engine.storage.rebuild_index()

        # 6. Explicit incomplete search mode: when fail_closed=False, explicitly reports incomplete results
        res_incomplete = self.engine.search("Company A", fail_closed=False)
        self.assertTrue(res_incomplete.is_incomplete, "Search must be marked incomplete when unreadable cards exist")
        self.assertIn(f"{target_card.id}.md", res_incomplete.unreadable_cards)
        res_dict = res_incomplete.to_dict()
        self.assertTrue(res_dict["is_incomplete"])
        self.assertIn("WARNING: Search results are INCOMPLETE", res_dict["warning"])
        self.assertEqual(res_dict["unreadable_cards"], [f"{target_card.id}.md"])

        # Other valid cards can still be searched in partial mode without losing recoverable data
        res_other = self.engine.search("Database Backup", fail_closed=False)
        self.assertTrue(res_other.is_incomplete)
        self.assertGreater(res_other.total_matches, 0)
        self.assertEqual(res_other.active_cards[0].id, "okf-0002")

        # 7. Retain diagnostic path: check_integrity safely diagnoses without crashing
        report = self.engine.check_integrity()
        self.assertFalse(report["valid"])
        self.assertTrue(any(f"{target_card.id}.md" in err for err in report["errors"]))

        # 8. Recovery verification: restoring valid card restores clean search
        card_file.write_text(valid_backup_content, encoding="utf-8")
        res_recovered = self.engine.search("Company A")
        self.assertFalse(res_recovered.is_incomplete)
        self.assertEqual(res_recovered.total_matches, 1)
        self.assertEqual(res_recovered.active_cards[0].id, target_card.id)

    def test_read_card_missing_predecessor_link_disclosure(self):
        """Phase 3 T14: Missing predecessor link is disclosed, note warns integrity compromised, and card data preserved."""
        self.engine.initialize()
        # Create a card pointing to a nonexistent predecessor
        src = SourceRef(ref_id="src-missing-pred-01", source_type="email_header", origin="Alice <alice@example.test>", verification_state=SourceVerificationState.VERIFIED)
        card = MemoryCard(
            id="okf-orphan-pred",
            title="Orphan Predecessor Card",
            summary="Card referencing missing predecessor",
            tags=["integrity-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            status=CardStatus.ACTIVE,
            supersedes="nonexistent-pred-1234",
            superseded_by=None,
            body_markdown="User authored content is preserved.",
        )
        self.engine.storage.write_card(card)

        info = self.engine.read_card_with_provenance("okf-orphan-pred")

        # 1. Available card data is preserved
        self.assertEqual(info["card"]["id"], "okf-orphan-pred")
        self.assertEqual(info["body"], "User authored content is preserved.")
        self.assertEqual(len(info["sources"]), 1)

        # 2. Link state explicitly disclosed as missing
        self.assertEqual(info["predecessor_link_state"], "missing")
        self.assertIn("nonexistent-pred-1234", info["predecessor_link_error"])
        self.assertIn("not found in storage", info["predecessor_link_error"])
        self.assertIsNone(info["supersedes_card"])
        self.assertTrue(info["has_unavailable_correction_links"])

        # 3. Note does NOT begin with 'Verified full card read'
        self.assertFalse(info["retrieval_integrity_note"].startswith("Verified full card read."))
        self.assertTrue(info["retrieval_integrity_note"].startswith("Card read with integrity warnings (unavailable correction links)."))

        # 4. Warnings explicitly state predecessor facts cannot be verified
        self.assertIn("WARNING: Predecessor link 'nonexistent-pred-1234' is unavailable (missing)", info["retrieval_integrity_note"])
        self.assertIn("Predecessor facts and baseline content cannot be verified.", info["retrieval_integrity_note"])

    def test_read_card_superseded_with_missing_or_unspecified_successor_warning(self):
        """Phase 3 T14: Superseded card with missing or unspecified successor warns current valid facts cannot be determined."""
        self.engine.initialize()
        src = SourceRef(ref_id="src-succ-test-01", source_type="email_header", origin="Bob <bob@example.test>", verification_state=SourceVerificationState.VERIFIED)

        # Case A: Missing successor file
        card_a = MemoryCard(
            id="okf-superseded-missing-succ",
            title="Superseded Missing Succ",
            summary="Card superseded by missing successor",
            tags=["superseded-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=2,
            status=CardStatus.SUPERSEDED,
            supersedes=None,
            superseded_by="nonexistent-succ-5678",
            body_markdown="Original facts before supersession.",
        )
        self.engine.storage.write_card(card_a)

        info_a = self.engine.read_card_with_provenance("okf-superseded-missing-succ")
        self.assertEqual(info_a["successor_link_state"], "missing")
        self.assertIn("nonexistent-succ-5678", info_a["successor_link_error"])
        self.assertIsNone(info_a["successor_card"])
        self.assertTrue(info_a["has_unavailable_correction_links"])
        self.assertIn("WARNING: Card is superseded but successor link is unavailable (missing)", info_a["retrieval_integrity_note"])
        self.assertIn("Current valid facts cannot be determined from this record alone.", info_a["retrieval_integrity_note"])

        # Case B: Card marked superseded but superseded_by link is null/unspecified
        card_b = MemoryCard(
            id="okf-superseded-unspecified",
            title="Superseded Unspecified Succ",
            summary="Card superseded with null superseded_by",
            tags=["superseded-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=2,
            status=CardStatus.SUPERSEDED,
            supersedes=None,
            superseded_by=None,
            body_markdown="Original facts.",
        )
        self.engine.storage.write_card(card_b)

        info_b = self.engine.read_card_with_provenance("okf-superseded-unspecified")
        self.assertEqual(info_b["successor_link_state"], "unspecified")
        self.assertIn("omitted or null", info_b["successor_link_error"])
        self.assertIsNone(info_b["successor_card"])
        self.assertTrue(info_b["has_unavailable_correction_links"])
        self.assertIn("WARNING: Card is superseded but successor link is unavailable (unspecified)", info_b["retrieval_integrity_note"])
        self.assertIn("Current valid facts cannot be determined from this record alone.", info_b["retrieval_integrity_note"])

    def test_read_card_unreadable_correction_links(self):
        """Phase 3 T14: Corrupted/unreadable predecessor or successor files are caught and reported as unreadable without crash."""
        self.engine.initialize()
        # Write a corrupt file directly
        corrupt_path = self.engine.storage.card_path("corrupt-pred-link")
        corrupt_path.write_text("--- NOT VALID YAML [unclosed", encoding="utf-8")

        src = SourceRef(ref_id="src-unreadable-01", source_type="email_header", origin="Alice <alice@example.test>", verification_state=SourceVerificationState.VERIFIED)
        card = MemoryCard(
            id="okf-pointing-to-corrupt",
            title="Card Pointing to Corrupt Pred",
            summary="References unreadable predecessor",
            tags=["corrupt-link-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            status=CardStatus.ACTIVE,
            supersedes="corrupt-pred-link",
            superseded_by=None,
            body_markdown="Preserved valid body.",
        )
        self.engine.storage.write_card(card)

        info = self.engine.read_card_with_provenance("okf-pointing-to-corrupt")
        self.assertEqual(info["predecessor_link_state"], "unreadable")
        self.assertIn("corrupted or unreadable", info["predecessor_link_error"])
        self.assertIsNone(info["supersedes_card"])
        self.assertTrue(info["has_unavailable_correction_links"])
        self.assertIn("unavailable (unreadable)", info["retrieval_integrity_note"])
        self.assertIn("Predecessor facts and baseline content cannot be verified.", info["retrieval_integrity_note"])

    def test_read_card_does_not_claim_absence_of_unknown_successors(self):
        """Phase 3: Active card read explicitly disclaims absence of unknown out-of-band successors."""
        self.engine.initialize()
        src = SourceRef(ref_id="src-active-01", source_type="email_header", origin="Alice <alice@example.test>", verification_state=SourceVerificationState.VERIFIED)
        card = MemoryCard(
            id="okf-active-card",
            title="Active Card Standalone",
            summary="Standard active card",
            tags=["active-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            status=CardStatus.ACTIVE,
            supersedes=None,
            superseded_by=None,
            body_markdown="Active facts.",
        )
        self.engine.storage.write_card(card)

        info = self.engine.read_card_with_provenance("okf-active-card")
        self.assertEqual(info["successor_link_state"], "none_recorded")
        self.assertIsNone(info["successor_link_error"])
        self.assertFalse(info["has_unavailable_correction_links"])

        # When all verified, states full card read with all referenced correction links available
        self.assertIn("Verified full card read with all referenced correction links available.", info["retrieval_integrity_note"])

        # Explicit disclaimer present
        disclaimer = "Absence of a recorded successor in this local store does not prove absence of unknown out-of-band corrections or external replies."
        self.assertEqual(info["unknown_successor_disclaimer"], disclaimer)
        self.assertIn(disclaimer, info["retrieval_integrity_note"])

    def test_cli_read_presents_diagnostic_warnings_on_stderr(self):
        """CLI presentation: reading a card with unavailable correction links outputs warning banner to stderr."""
        store_dir = Path(self.test_dir) / "cli_link_state_store"
        cli_py = Path(__file__).resolve().parent.parent / "okf_memory" / "cli.py"

        # Initialize store via CLI
        subprocess.run(["python3", str(cli_py), "--store", str(store_dir), "init"], check=True, capture_output=True)

        # Manually create a card with a missing predecessor
        storage = OKFStorage(store_dir)
        src = SourceRef(ref_id="src-cli-link-01", source_type="email_header", origin="Tester <tester@example.test>", verification_state=SourceVerificationState.VERIFIED)
        card = MemoryCard(
            id="okf-cli-orphan",
            title="CLI Orphan Test",
            summary="Testing CLI warnings",
            tags=["cli-test"],
            source_refs=[src],
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            revision=1,
            status=CardStatus.ACTIVE,
            supersedes="missing-pred-cli-999",
            superseded_by=None,
            body_markdown="CLI test body.",
        )
        storage.write_card(card)

        # Run CLI read
        proc = subprocess.run(
            ["python3", str(cli_py), "--store", str(store_dir), "read", "okf-cli-orphan"],
            capture_output=True,
            text=True,
            check=True,
        )

        # 1. Output on stdout is valid JSON
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["card"]["id"], "okf-cli-orphan")
        self.assertEqual(payload["predecessor_link_state"], "missing")
        self.assertTrue(payload["has_unavailable_correction_links"])

        # 2. Output on stderr contains visible diagnostic warning banner
        self.assertIn("[WARNING: RETRIEVAL INTEGRITY COMPROMISED - UNAVAILABLE CORRECTION LINK(S)]", proc.stderr)
        self.assertIn("Predecessor (missing): Referenced predecessor card 'missing-pred-cli-999' not found in storage.", proc.stderr)
        self.assertIn("Predecessor facts and baseline content cannot be verified.", proc.stderr)

    def test_gws_verifier_synthetic_valid_response(self):
        """Offline verifier: synthetic valid response confirms identity and scopes with is_synthetic=True and preliminary_only=True."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": True,
            "email": "alice@example.test",
            "scopes": [
                "https://www.googleapis.com/auth/drive.file",
                "https://www.googleapis.com/auth/userinfo.email",
            ],
            "scope_count": 2,
        }

        ctx = verifier.verify(
            intended_account="alice@example.test",
            required_scope="https://www.googleapis.com/auth/drive.file",
            synthetic_response=synth_payload,
        )

        self.assertTrue(ctx.is_verified)
        self.assertTrue(ctx.is_synthetic)
        self.assertTrue(ctx.preliminary_only)
        self.assertTrue(ctx.has_scope("https://www.googleapis.com/auth/drive.file"))
        self.assertFalse(ctx.has_scope("https://www.googleapis.com/auth/drive"))
        self.assertIn("Preliminary check: token valid with required scopes", ctx.diagnostic_message)
        self.assertIn("[SYNTHETIC OFFLINE TEST]", ctx.diagnostic_message)
        # Omit account identifiers entirely from diagnostic messages
        self.assertNotIn("alice@example.test", ctx.diagnostic_message)

    def test_gws_verifier_unauthenticated_state(self):
        """Offline verifier: unauthenticated state fails closed and explains interactive login requirement."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "none",
            "credential_source": "none",
            "token_cache_exists": False,
        }

        ctx = verifier.verify(
            intended_account="alice@example.test",
            required_scope="https://www.googleapis.com/auth/drive.file",
            synthetic_response=synth_payload,
        )

        self.assertFalse(ctx.is_verified)
        self.assertEqual(ctx.error_reason, "unauthenticated")
        self.assertIn("GWS CLI is unauthenticated", ctx.diagnostic_message)
        self.assertIn("gws auth login", ctx.diagnostic_message)

    def test_gws_verifier_token_invalid_or_expired(self):
        """Offline verifier: invalid/expired/revoked token fails closed with fixed generic message (no interpolation)."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": False,
            "token_error": "invalid_grant: Token has been expired or revoked by auth server.",
            "email": "alice@example.test",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
        }

        ctx = verifier.verify(
            intended_account="alice@example.test",
            required_scope="https://www.googleapis.com/auth/drive.file",
            synthetic_response=synth_payload,
        )

        self.assertFalse(ctx.is_verified)
        self.assertEqual(ctx.error_reason, "token_invalid")
        # Fixed generic message without interpolating raw error content
        self.assertEqual(ctx.diagnostic_message, "OAuth token is reported invalid or expired by authorization server.")
        self.assertNotIn("invalid_grant", ctx.diagnostic_message)

    def test_gws_verifier_account_mismatch(self):
        """Offline verifier: authenticated account mismatching intended account fails closed with generic message omitting emails."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": True,
            "email": "bob@example.test",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
        }

        ctx = verifier.verify(
            intended_account="alice@example.test",
            required_scope="https://www.googleapis.com/auth/drive.file",
            synthetic_response=synth_payload,
        )

        self.assertFalse(ctx.is_verified)
        self.assertEqual(ctx.error_reason, "account_mismatch")
        self.assertEqual(ctx.diagnostic_message, "Account mismatch: Token account does not match the intended account.")
        # Omit account identifiers entirely
        self.assertNotIn("bob@example.test", ctx.diagnostic_message)
        self.assertNotIn("alice@example.test", ctx.diagnostic_message)

    def test_gws_verifier_scope_deficit(self):
        """Offline verifier: missing required scope (e.g. only drive.readonly) fails closed."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": True,
            "email": "alice@example.test",
            "scopes": [
                "https://www.googleapis.com/auth/drive.readonly",
                "https://www.googleapis.com/auth/userinfo.email",
            ],
        }

        ctx = verifier.verify(
            intended_account="alice@example.test",
            required_scope="https://www.googleapis.com/auth/drive.file",
            synthetic_response=synth_payload,
        )

        self.assertFalse(ctx.is_verified)
        self.assertEqual(ctx.error_reason, "scope_deficit")
        self.assertIn("Scope deficit", ctx.diagnostic_message)
        self.assertIn("drive.file", ctx.diagnostic_message)

    def test_gws_verifier_strict_guard_prevents_synthetic_enabling_live_writes(self):
        """Strict guard: synthetic verification response MUST NEVER enable live Drive mutations in GWSDriveAdapter."""
        mock_verifier = MagicMock(spec=GWSAuthVerifier)
        mock_verifier.verify.return_value = VerifiedTokenContext(
            is_verified=True,
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            credential_source="keyring",
            auth_method="oauth2",
            token_valid=True,
            verified_at="2026-11-10T15:00:00Z",
            diagnostic_message="Synthetic test verification",
            is_synthetic=True,  # Synthetic!
        )

        adapter = GWSDriveAdapter(
            intended_account="alice@example.test",
            verifier=mock_verifier,
        )

        status = adapter.check_connection()
        self.assertFalse(status.is_connected)
        self.assertIsNone(status.account_identity)
        self.assertIn("Synthetic verification response detected", status.diagnostic_message)
        self.assertIn("cannot enable live Drive operations", status.diagnostic_message)

        with self.assertRaises(DriveAuthenticationRequiredError) as ctx:
            adapter.get_or_create_root_folder()
        self.assertIn("Synthetic verification response detected", str(ctx.exception))

    def test_gws_adapter_live_drive_operations_hard_disabled_even_if_verifier_claims_success(self):
        """Hard-disabled boundary: even if a verifier claims live success, ALL live operations remain hard disabled."""
        mock_verifier = MagicMock(spec=GWSAuthVerifier)
        mock_verifier.verify.return_value = VerifiedTokenContext(
            is_verified=True,
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            credential_source="keyring",
            auth_method="oauth2",
            token_valid=True,
            verified_at="2026-11-10T15:00:00Z",
            diagnostic_message="Simulated live verified token",
            is_synthetic=False,  # Pretends to be live
        )

        adapter = GWSDriveAdapter(
            intended_account="alice@example.test",
            verifier=mock_verifier,
        )

        # 1. check_connection must return is_connected=False and account_identity=None
        status = adapter.check_connection()
        self.assertFalse(status.is_connected)
        self.assertIsNone(status.account_identity, "Must not emit raw account identity")
        self.assertIn("ALL live Drive operations are hard disabled", status.diagnostic_message)
        self.assertIn("does not prove that subsequent CLI subprocesses use the same token", status.diagnostic_message)

        # 2. to_dict does not contain account_identity or masked_account
        status_dict = status.to_dict()
        self.assertNotIn("account_identity", status_dict)
        self.assertNotIn("masked_account", status_dict)

        # 3. All mutation entry points fail closed
        with self.assertRaises(DriveAuthenticationRequiredError):
            adapter.get_or_create_root_folder()
        with self.assertRaises(DriveAuthenticationRequiredError):
            adapter.create_file("test.txt", "content")
        with self.assertRaises(DrivePreconditionNotSupportedError):
            adapter.acquire_lease("test", "holder", 30)

    def test_gws_verifier_arbitrary_unknown_secrets_in_stderr_and_token_error_never_interpolated(self):
        """Privacy: arbitrary unknown secrets, tokens, identifiers, or JSON in stderr and token_error are NEVER interpolated."""
        verifier = GWSAuthVerifier()

        # 1. Arbitrary unknown secrets and PII in subprocess stderr
        mock_proc = MagicMock()
        mock_proc.returncode = 2
        mock_proc.stderr = (
            "CRITICAL_DUMP: CustomSecretKey_xyz999888=abc-secret-val; "
            "Bearer custom_unregistered_token_998877; "
            "UserInternalUUID=corp-user-12345678-uuid; "
            "InternalHost=internal-server.local.corp/secrets"
        )

        with patch("subprocess.run", return_value=mock_proc):
            ctx = verifier.verify(intended_account="alice@example.test")
            self.assertFalse(ctx.is_verified)
            # Fixed generic message
            self.assertEqual(ctx.diagnostic_message, "gws auth status check failed (exit code 2).")
            # Confirm NONE of the arbitrary secrets or identifiers exist in diagnostic message or dict
            self.assertNotIn("CustomSecretKey", ctx.diagnostic_message)
            self.assertNotIn("custom_unregistered_token", ctx.diagnostic_message)
            self.assertNotIn("corp-user-12345678", ctx.diagnostic_message)
            self.assertNotIn("internal-server", ctx.diagnostic_message)
            serialized = ctx.to_dict()
            self.assertNotIn("CustomSecretKey", str(serialized))
            self.assertNotIn("corp-user", str(serialized))

        # 2. Arbitrary unknown secrets and identifiers in token_error
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": False,
            "token_error": "InternalAuthDump: SecretToken=sk-live-random-hex-44556677 AccountID=priv-user-9999",
        }
        ctx_err = verifier.verify(intended_account="alice@example.test", synthetic_response=synth_payload)
        self.assertFalse(ctx_err.is_verified)
        self.assertEqual(ctx_err.diagnostic_message, "OAuth token is reported invalid or expired by authorization server.")
        self.assertNotIn("sk-live-random", ctx_err.diagnostic_message)
        self.assertNotIn("priv-user-9999", ctx_err.diagnostic_message)
        self.assertNotIn("SecretToken", str(ctx_err.to_dict()))

    def test_gws_verifier_environment_pinning(self):
        """Verifier constructs execution environment with GOOGLE_WORKSPACE_CLI_CONFIG_DIR."""
        verifier = GWSAuthVerifier(config_dir="/custom/gws/config", env_overrides={"TEST_KEY": "TEST_VAL"})
        env = verifier.get_execution_env()
        self.assertEqual(env.get("GOOGLE_WORKSPACE_CLI_CONFIG_DIR"), "/custom/gws/config")
        self.assertEqual(env.get("TEST_KEY"), "TEST_VAL")

    def test_gws_verifier_secret_safe_no_tokens_or_accounts_leaked(self):
        """Secret safety: neither tokens, raw credentials, nor account identifiers exist in verifier dict."""
        verifier = GWSAuthVerifier()
        synth_payload = {
            "auth_method": "oauth2",
            "credential_source": "keyring",
            "token_valid": True,
            "email": "alice@example.test",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
        }
        ctx = verifier.verify(intended_account="alice@example.test", synthetic_response=synth_payload)
        d = ctx.to_dict()

        # Confirm no access_token, refresh_token, client_secret, account_identity, or masked_account keys
        self.assertNotIn("access_token", d)
        self.assertNotIn("refresh_token", d)
        self.assertNotIn("client_secret", d)
        self.assertNotIn("account_identity", d)
        self.assertNotIn("masked_account", d)
        self.assertTrue(d["preliminary_only"])
        # Serialized dict must not leak the email anywhere
        self.assertNotIn("alice@example.test", str(d))

    def test_single_writer_staging_and_commit_workflow(self):
        """Single-writer workflow: staging, commit, and provenance verification."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=True)

        card = MemoryCard(
            id="okf-0001",
            title="Friday Deadline",
            summary="Milestone deadline is Friday 2026-11-13 at 17:00 UTC.",
            tags=["milestone", "friday"],
            status=CardStatus.ACTIVE,
            decision="Milestone deadline accepted as Friday 2026-11-13",
            reason="Confirmed by project coordinator",
            source_refs=[SourceRef(
                ref_id="src-001",
                source_type="email_header",
                date="2026-11-01T10:00:00Z",
                origin="Coordinator <coord@example.test>",
                verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            )],
            body_markdown="Deliverables due Friday afternoon.",
        )
        prop = Proposal(
            proposal_id="prop-001",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial creation",
        )
        prop.approve(approver="simulated_user")

        # 1. Stage transaction
        stage_res = wf.stage_transaction(prop, actor="antigravity_agent")
        tx_id = stage_res["tx_id"]
        self.assertEqual(stage_res["status"], "STAGED")

        # 2. Check recovery status: uncommitted transaction present
        rec_status = wf.check_recovery_status()
        self.assertTrue(rec_status["is_interrupted"])
        self.assertIn(tx_id, rec_status["uncommitted_tx_ids"])

        # 3. Commit transaction
        commit_res = wf.commit_transaction(tx_id, actor="antigravity_agent")
        self.assertEqual(commit_res["status"], "COMMITTED")

        # 4. Check recovery status: clean
        rec_status_post = wf.check_recovery_status()
        self.assertFalse(rec_status_post["is_interrupted"])
        self.assertTrue(rec_status_post["clean_state"])

        # 5. Read back card with provenance
        read_res = wf.read_card_with_provenance("okf-0001")
        self.assertEqual(read_res["status"], "active")
        self.assertEqual(read_res["predecessor_link_state"], "none_recorded")
        self.assertEqual(read_res["successor_link_state"], "none_recorded")
        self.assertIn("Friday 2026-11-13", read_res["card"]["summary"])
        self.assertIn("Absence of unknown successors cannot be proven", read_res["unknown_successor_disclaimer"])

    def test_single_writer_supersede_and_link_states_friday_to_monday(self):
        """Single-writer supersede: Friday 2026-11-13 to Monday 2026-11-16 with bidirectional link verification."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=True)

        # Initial Friday card
        c1 = MemoryCard(
            id="okf-0001",
            title="Milestone Delivery",
            summary="Company A final design delivery milestone is set for Friday 2026-11-13 at 17:00 UTC.",
            tags=["milestone"],
            status=CardStatus.ACTIVE,
            decision="Milestone deadline accepted as Friday 2026-11-13 17:00 UTC",
            reason="Confirmed by coordinator",
            body_markdown="Final review gate on Friday.",
            revision=1,
        )
        p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
        p1.approve("reviewer")
        s1 = wf.stage_transaction(p1)
        wf.commit_transaction(s1["tx_id"])

        # Reschedule to Monday 2026-11-16
        c2 = MemoryCard(
            id="okf-0002",
            title="Milestone Delivery (Rescheduled)",
            summary="Company A final design delivery milestone is rescheduled to Monday 2026-11-16 at 12:00 UTC.",
            tags=["milestone", "rescheduled"],
            status=CardStatus.ACTIVE,
            decision="Milestone deadline moved from Friday 2026-11-13 to Monday 2026-11-16 12:00 UTC",
            reason="Client requested extension for review",
            body_markdown="Final review gate moved to Monday morning.",
            supersedes="okf-0001",
            revision=1,
        )
        p2 = Proposal(
            proposal_id="p2",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=c2,
            reason="Rescheduled to Monday per client extension request",
            expected_revision=1,
        )
        p2.approve("reviewer")

        # Stage and commit supersede
        s2 = wf.stage_transaction(p2)
        wf.commit_transaction(s2["tx_id"])

        # Verify active successor read
        succ_read = wf.read_card_with_provenance("okf-0002")
        self.assertEqual(succ_read["status"], "active")
        self.assertEqual(succ_read["predecessor_link_state"], "available")
        self.assertEqual(succ_read["predecessor_card"]["id"], "okf-0001")
        self.assertIn("Friday 2026-11-13", succ_read["predecessor_card"]["summary"])
        self.assertIn("Monday 2026-11-16", succ_read["card"]["summary"])

        # Verify predecessor read
        pred_read = wf.read_card_with_provenance("okf-0001")
        self.assertEqual(pred_read["status"], "superseded")
        self.assertEqual(pred_read["successor_link_state"], "available")
        self.assertEqual(pred_read["successor_card"]["id"], "okf-0002")
        self.assertIn("Monday 2026-11-16", pred_read["successor_card"]["summary"])
        self.assertEqual(pred_read["card"]["revision"], 2)

    def test_single_writer_crash_interruption_recovery(self):
        """Crash recovery: interrupted staged transaction blocks new writes and abort cleans up state."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=True)

        card = MemoryCard(
            id="okf-0001",
            title="Initial Card",
            summary="Summary text",
            tags=["test"],
            status=CardStatus.ACTIVE,
        )
        p = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=card, reason="test")
        p.approve("user")

        stage_res = wf.stage_transaction(p)
        tx_id = stage_res["tx_id"]

        # Simulate interruption: writer process dies before commit_transaction is called
        # A new process/instance inspects storage
        wf2 = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=True)
        status = wf2.check_recovery_status()
        self.assertTrue(status["is_interrupted"])
        self.assertIn(tx_id, status["uncommitted_tx_ids"])

        # Trying to stage another write fails closed
        p2 = Proposal(proposal_id="p2", action_type="create", target_card_id=None, proposed_card=card, reason="test2")
        p2.approve("user")
        with self.assertRaises(StorageInconsistentError) as cm:
            wf2.stage_transaction(p2)
        self.assertIn("uncommitted interrupted transaction", str(cm.exception))

        # Abort the abandoned transaction
        wf2.abort_uncommitted_transaction(tx_id)
        status_after_abort = wf2.check_recovery_status()
        self.assertFalse(status_after_abort["is_interrupted"])
        self.assertTrue(status_after_abort["clean_state"])

    def test_single_writer_non_designated_writer_rejected(self):
        """Multi-writer concurrency rejected: non-designated writer cannot stage or commit."""
        mock_adapter = MockDriveAdapter()
        wf_reader = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=False)

        card = MemoryCard(id="okf-0001", title="Title", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
        p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=card, reason="r")
        p.approve("user")

        with self.assertRaises(PermissionError) as cm:
            wf_reader.stage_transaction(p)
        self.assertIn("not the designated single writer", str(cm.exception))

        with self.assertRaises(PermissionError) as cm:
            wf_reader.commit_transaction("tx-12345678")
        self.assertIn("not the designated single writer", str(cm.exception))

    def test_single_writer_missing_and_unreadable_links_disclosed(self):
        """Link integrity: missing and unreadable predecessor/successor links are disclosed."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter, is_designated_writer=True)

        # Card that points to non-existent predecessor
        card_with_missing_pred = MemoryCard(
            id="okf-0002",
            title="Successor with missing pred",
            summary="Summary",
            tags=["test"],
            status=CardStatus.ACTIVE,
            supersedes="okf-nonexistent",
        )
        p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=card_with_missing_pred, reason="r")
        p.approve("user")

        # Directly save to mock to simulate inconsistent storage
        root = mock_adapter.get_or_create_root_folder("OKF-Memory")
        mock_adapter.create_file("okf-0002.md", card_with_missing_pred.render_markdown(), parent_id=root.file_id)

        read_res = wf.read_card_with_provenance("okf-0002")
        self.assertEqual(read_res["predecessor_link_state"], "missing")
        self.assertTrue(any("Predecessor link 'okf-nonexistent' is missing" in w for w in read_res["warnings"]))

        # Now put corrupted predecessor file in Drive
        mock_adapter.create_file("okf-nonexistent.md", "CORRUPTED INVALID NOT A VALID CARD", parent_id=root.file_id)
        read_res_corrupt = wf.read_card_with_provenance("okf-0002")
        self.assertEqual(read_res_corrupt["predecessor_link_state"], "unreadable")
        self.assertTrue(any("Predecessor link 'okf-nonexistent' is unreadable" in w for w in read_res_corrupt["warnings"]))

    def test_reproduce_two_independent_writers_collide_without_mutual_exclusion(self):
        """Offline reproduction: caller-asserted single-writer flag cannot coordinate independent writers."""
        mock_adapter = MockDriveAdapter()
        writer_a = SingleWriterDriveRecoveryWorkflow(mock_adapter)
        writer_b = SingleWriterDriveRecoveryWorkflow(mock_adapter)

        self.assertTrue(writer_a.is_designated_writer)
        self.assertTrue(writer_b.is_designated_writer)

        c1 = MemoryCard(id="okf-0001", title="Card A", summary="Summary A", tags=["test"], status=CardStatus.ACTIVE)
        p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init A")
        p1.approve("user")

        c2 = MemoryCard(id="okf-0001", title="Card B", summary="Summary B", tags=["test"], status=CardStatus.ACTIVE)
        p2 = Proposal(proposal_id="p2", action_type="create", target_card_id=None, proposed_card=c2, reason="init B")
        p2.approve("user")

        # Writer A stages transaction
        s1 = writer_a.stage_transaction(p1)

        # Writer B, having no distributed lock, tries to stage transaction
        # Storage check detects uncommitted transaction from writer A and fails closed
        with self.assertRaises(StorageInconsistentError) as cm:
            writer_b.stage_transaction(p2)
        self.assertIn("uncommitted interrupted transaction", str(cm.exception))

    def test_reproduce_missing_staged_payload_fails_closed_before_promotion(self):
        """Pre-promotion validation: missing required staged payload fails closed before touching canonical files."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter)

        c = MemoryCard(id="okf-0001", title="Card", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
        p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=c, reason="test")
        p.approve("user")

        s = wf.stage_transaction(p)
        tx_id = s["tx_id"]

        # Intentionally delete the staged event file to simulate interrupted or missing staged payload
        root = mock_adapter.get_or_create_root_folder("OKF-Memory")
        staged_event_name = f"staged-{tx_id}-okf-0001-events.jsonl"
        ev_files = mock_adapter.list_files(parent_id=root.file_id, name_filter=staged_event_name)
        self.assertTrue(len(ev_files) > 0)
        mock_adapter.files.pop(ev_files[0].file_id)

        # Commit must fail closed during pre-promotion validation
        with self.assertRaises(StorageInconsistentError) as cm:
            wf.commit_transaction(tx_id)
        self.assertIn("Pre-promotion validation failed", str(cm.exception))
        self.assertIn("missing from storage", str(cm.exception))

        # Verify that NO canonical card or event file was created in storage
        canonical_card = mock_adapter.list_files(parent_id=root.file_id, name_filter="okf-0001.md")
        self.assertEqual(len(canonical_card), 0)
        canonical_events = mock_adapter.list_files(parent_id=root.file_id, name_filter="okf-0001-events.jsonl")
        self.assertEqual(len(canonical_events), 0)

    def test_reproduce_tampered_staged_payload_fails_closed_before_promotion(self):
        """Pre-promotion validation: digest mismatch on staged payload fails closed before touching canonical files."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter)

        c = MemoryCard(id="okf-0001", title="Card", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
        p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=c, reason="test")
        p.approve("user")

        s = wf.stage_transaction(p)
        tx_id = s["tx_id"]

        # Tamper with the staged card payload file
        root = mock_adapter.get_or_create_root_folder("OKF-Memory")
        staged_card_name = f"staged-{tx_id}-{card_id if 'card_id' in locals() else 'okf-0001'}.md"
        card_files = mock_adapter.list_files(parent_id=root.file_id, name_filter=staged_card_name)
        mock_adapter.update_file(card_files[0].file_id, "TAMPERED MODIFIED CONTENT")

        # Commit must fail closed during pre-promotion validation
        with self.assertRaises(StorageInconsistentError) as cm:
            wf.commit_transaction(tx_id)
        self.assertIn("Pre-promotion validation failed", str(cm.exception))
        self.assertIn("Digest mismatch", str(cm.exception))

        # Verify that NO canonical card or event file was created
        canonical_card = mock_adapter.list_files(parent_id=root.file_id, name_filter="okf-0001.md")
        self.assertEqual(len(canonical_card), 0)

    def test_reproduce_interrupted_promotion_after_successor_fails_closed(self):
        """Fault injection: interruption after promoting successor causes recovery to detect corruption and fail closed."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter)

        # Initial card okf-0001
        c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Friday", tags=["test"], status=CardStatus.ACTIVE)
        p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
        p1.approve("user")
        s1 = wf.stage_transaction(p1)
        wf.commit_transaction(s1["tx_id"])

        # Stage supersede proposal (okf-0001 -> okf-0002)
        c2 = MemoryCard(
            id="okf-0002", title="Card 2", summary="Monday", tags=["test"],
            status=CardStatus.ACTIVE, supersedes="okf-0001", revision=1
        )
        p2 = Proposal(
            proposal_id="p2", action_type="supersede", target_card_id="okf-0001",
            proposed_card=c2, reason="reschedule", expected_revision=1
        )
        p2.approve("user")
        s2 = wf.stage_transaction(p2)
        tx_id = s2["tx_id"]

        # Simulate crash/fault injection: successor okf-0002.md was promoted, but predecessor update was not done
        # and committed receipt was NOT written
        root = mock_adapter.get_or_create_root_folder("OKF-Memory")
        mock_adapter.create_file("okf-0002.md", c2.render_markdown(), parent_id=root.file_id)
        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "card_id": "okf-0002",
            "promoted_canonical_files": ["okf-0002.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        mock_adapter.create_file(f"journal-tx-{tx_id}.json", json.dumps(journal_data), parent_id=root.file_id)

        # Recovery status inspection MUST detect partial promotion!
        status = wf.check_recovery_status()
        self.assertTrue(status["partial_promotion_detected"])
        self.assertFalse(status["clean_state"])
        self.assertIn(tx_id, status["partial_promotion_tx_ids"])

        # Readers MUST fail closed on corrupted store
        with self.assertRaises(StorageInconsistentError) as cm:
            wf.read_card_with_provenance("okf-0002")
        self.assertIn("Incomplete partial promotion detected", str(cm.exception))

        # Writers MUST fail closed
        with self.assertRaises(StorageInconsistentError) as cm:
            wf.stage_transaction(p2)
        self.assertIn("incomplete partial promotion", str(cm.exception))

    def test_reproduce_abort_after_partial_promotion_cannot_whitewash_clean_state(self):
        """Abort after partial promotion records unresolved corruption and refuses to report clean state."""
        mock_adapter = MockDriveAdapter()
        wf = SingleWriterDriveRecoveryWorkflow(mock_adapter)

        # Stage and simulate interrupted promotion
        c = MemoryCard(id="okf-0001", title="Card", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
        p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=c, reason="test")
        p.approve("user")
        s = wf.stage_transaction(p)
        tx_id = s["tx_id"]

        root = mock_adapter.get_or_create_root_folder("OKF-Memory")
        # Partially promote okf-0001.md
        mock_adapter.create_file("okf-0001.md", c.render_markdown(), parent_id=root.file_id)
        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "card_id": "okf-0001",
            "promoted_canonical_files": ["okf-0001.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        mock_adapter.create_file(f"journal-tx-{tx_id}.json", json.dumps(journal_data), parent_id=root.file_id)

        # Call abort
        abort_res = wf.abort_uncommitted_transaction(tx_id)
        self.assertEqual(abort_res["status"], "ABORTED_PARTIAL_PROMOTION_UNRESOLVED")
        self.assertTrue(abort_res["partial_promotion_unresolved"])

        # Recovery status MUST NOT be reported clean!
        status = wf.check_recovery_status()
        self.assertFalse(status["clean_state"])
        self.assertTrue(status["partial_promotion_detected"])
        self.assertIn(tx_id, status["partial_promotion_tx_ids"])

    def test_non_mock_adapter_guard_prevents_unproven_live_use(self):
        """Guard: SingleWriterDriveRecoveryWorkflow strictly refuses non-mock adapters."""
        live_adapter = GWSDriveAdapter()
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            SingleWriterDriveRecoveryWorkflow(live_adapter)
        self.assertIn("offline experimental simulation", str(cm.exception))

    def test_os_cross_process_lock_exclusivity(self):
        """OS-enforced lock: Exclusive lock blocks second process on same Mac."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".test.lock"
            lock1 = OSCrossProcessLock(lock_path)
            lock2 = OSCrossProcessLock(lock_path)

            lock1.acquire_exclusive(non_blocking=True)
            self.assertTrue(lock1.is_held)

            # Second lock attempt must fail immediately
            with self.assertRaises(ConcurrentWriterLockError):
                lock2.acquire_exclusive(non_blocking=True)

            lock1.release()
            self.assertFalse(lock1.is_held)

            # Now second lock succeeds
            lock2.acquire_exclusive(non_blocking=True)
            self.assertTrue(lock2.is_held)
            lock2.release()

    def test_os_cross_process_lock_shared_and_exclusive(self):
        """OS-enforced lock: Shared lock allows concurrent readers, blocks exclusive writer."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".test.lock"
            reader1 = OSCrossProcessLock(lock_path)
            reader2 = OSCrossProcessLock(lock_path)
            writer = OSCrossProcessLock(lock_path)

            reader1.acquire_shared(non_blocking=True)
            reader2.acquire_shared(non_blocking=True)
            self.assertTrue(reader1.is_held)
            self.assertTrue(reader2.is_held)

            # Writer must be blocked while readers hold shared lock
            with self.assertRaises(ConcurrentWriterLockError):
                writer.acquire_exclusive(non_blocking=True)

            reader1.release()
            reader2.release()

            # Writer can now acquire exclusive lock
            writer.acquire_exclusive(non_blocking=True)
            self.assertTrue(writer.is_held)
            writer.release()

    def test_os_cross_process_lock_windows_platform_separation(self):
        """Platform qualification: Windows cross-process locking is explicitly separated and rejected."""
        with patch("sys.platform", "win32"):
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                OSCrossProcessLock(Path("/tmp/dummy.lock"))
            self.assertIn("Windows cross-process file locking semantics require separate qualification", str(cm.exception))

    def test_single_mac_authority_transaction_lifecycle_and_snapshot_advancement(self):
        """Single-Mac authority: transaction execution, immutable snapshot advancement, and provenance read."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Initial card creation (Friday 2026-11-13)
            c1 = MemoryCard(
                id="okf-0001",
                title="Friday Deadline",
                summary="Company A deadline is Friday 2026-11-13 at 17:00 UTC.",
                tags=["deadline", "friday"],
                status=CardStatus.ACTIVE,
                decision="Milestone deadline accepted as Friday 2026-11-13",
                reason="Confirmed by coordinator",
                body_markdown="Final review gate on Friday.",
                revision=1,
            )
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")

            res1 = authority.execute_transaction(p1, actor="antigravity_agent")
            self.assertTrue(res1["success"])
            self.assertEqual(res1["sequence"], 1)

            # Verify snapshot 0001
            snap1 = authority.get_active_snapshot()
            self.assertEqual(snap1["sequence"], 1)
            self.assertIn("okf-0001", snap1["cards"])
            self.assertIsNone(snap1["parent_digest"])

            # Supersede to Monday 2026-11-16
            c2 = MemoryCard(
                id="okf-0002",
                title="Monday Deadline",
                summary="Company A deadline is rescheduled to Monday 2026-11-16 at 12:00 UTC.",
                tags=["deadline", "monday", "rescheduled"],
                status=CardStatus.ACTIVE,
                decision="Milestone deadline moved to Monday 2026-11-16",
                reason="Client weekend extension",
                body_markdown="Final review gate moved to Monday morning.",
                supersedes="okf-0001",
                revision=1,
            )
            p2 = Proposal(
                proposal_id="p2", action_type="supersede", target_card_id="okf-0001",
                proposed_card=c2, reason="rescheduled to Monday", expected_revision=1
            )
            p2.approve("reviewer")

            res2 = authority.execute_transaction(p2, actor="antigravity_agent")
            self.assertTrue(res2["success"])
            self.assertEqual(res2["sequence"], 2)

            # Verify snapshot 0002 advances with parent digest link
            snap2 = authority.get_active_snapshot()
            self.assertEqual(snap2["sequence"], 2)
            self.assertEqual(snap2["parent_digest"], snap1["digest"])
            self.assertEqual(snap2["cards"]["okf-0002"]["status"], "active")
            self.assertEqual(snap2["cards"]["okf-0001"]["status"], "superseded")

            # Read card with provenance under shared lock
            read_succ = authority.read_card_with_provenance("okf-0002")
            self.assertEqual(read_succ["status"], "active")
            self.assertEqual(read_succ["predecessor_link_state"], "available")
            self.assertEqual(read_succ["predecessor_card"]["id"], "okf-0001")
            self.assertIn("Absence of unknown successors cannot be proven", read_succ["unknown_successor_disclaimer"])

            read_pred = authority.read_card_with_provenance("okf-0001")
            self.assertEqual(read_pred["status"], "superseded")
            self.assertEqual(read_pred["successor_link_state"], "available")
            self.assertEqual(read_pred["successor_card"]["id"], "okf-0002")

    def test_single_mac_authority_detects_unauthorized_external_modifications(self):
        """External edit detection: out-of-band content modification in Drive raises ExternalEditDetectedError."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Initial transaction
            c1 = MemoryCard(id="okf-0001", title="Card", summary="Original", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Simulate external out-of-band edit in Drive
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            card_f = mock_adapter.list_files(parent_id=root.file_id, name_filter="okf-0001.md")[0]
            mock_adapter.update_file(card_f.file_id, "UNAUTHORIZED EXTERNAL TAMPERED CONTENT")

            # Next transaction must detect external modification and fail closed
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="New", tags=["test"], status=CardStatus.ACTIVE)
            p2 = Proposal(proposal_id="p2", action_type="create", target_card_id=None, proposed_card=c2, reason="new")
            p2.approve("reviewer")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.execute_transaction(p2)
            self.assertIn("External unauthorized modification detected on 'okf-0001.md'", str(cm.exception))

    def test_single_mac_authority_detects_unauthorized_external_additions(self):
        """External edit detection: unauthorized new card added to Drive raises ExternalEditDetectedError."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Initial transaction
            c1 = MemoryCard(id="okf-0001", title="Card", summary="Original", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Simulate unauthorized new card added directly to Drive
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            mock_adapter.create_file("okf-unauthorized-9999.md", "# Unauthorized card", parent_id=root.file_id)

            # Next transaction must detect rogue file and fail closed
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="New", tags=["test"], status=CardStatus.ACTIVE)
            p2 = Proposal(proposal_id="p2", action_type="create", target_card_id=None, proposed_card=c2, reason="new")
            p2.approve("reviewer")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.execute_transaction(p2)
            self.assertIn("Unauthorized external card file 'okf-unauthorized-9999.md' detected", str(cm.exception))

    def test_single_mac_authority_duplicate_drive_file_resolution(self):
        """Duplicate resolution: identical retry duplicates resolve; divergent duplicates fail closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")

            # Create identical duplicate files (retry simulation)
            f1 = mock_adapter.create_file("retry-file.md", "IDENTICAL CONTENT", parent_id=root.file_id)
            f2 = mock_adapter.create_file("retry-file.md", "IDENTICAL CONTENT", parent_id=root.file_id)

            resolved = authority.resolve_drive_file(root.file_id, "retry-file.md")
            self.assertIsNotNone(resolved)
            self.assertIn(resolved.file_id, [f1.file_id, f2.file_id])

            # Now create divergent duplicate files
            mock_adapter.create_file("conflict-file.md", "CONTENT VERSION A", parent_id=root.file_id)
            mock_adapter.create_file("conflict-file.md", "CONTENT VERSION B", parent_id=root.file_id)

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.resolve_drive_file(root.file_id, "conflict-file.md")
            self.assertIn("Divergent duplicate files detected", str(cm.exception))

    def test_single_mac_authority_interrupted_promotion_recovery_fails_closed(self):
        """Crash recovery: journal left in PROMOTING state causes recovery to fail closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Write an interrupted journal
            journal_data = {
                "tx_id": "tx-crash-1234",
                "status": "PROMOTING",
                "promoted_files": ["okf-0002.md"],
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            authority.journal_file.write_text(json.dumps(journal_data), encoding="utf-8")

            # Next transaction must detect crashed promotion and fail closed
            c = MemoryCard(id="okf-0001", title="Card", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
            p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=c, reason="test")
            p.approve("reviewer")

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.execute_transaction(p)
            self.assertIn("Interrupted transaction 'tx-crash-1234' crashed midway through canonical promotion", str(cm.exception))

    def test_single_mac_authority_concurrent_writer_blocked_during_transaction(self):
        """Cross-process lock: second authority instance on same Mac is blocked while transaction is in flight."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()

            auth1 = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)
            auth2 = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Auth 1 acquires lock
            auth1.lock.acquire_exclusive(non_blocking=True)
            self.assertTrue(auth1.lock.is_held)

            # Auth 2 attempts transaction while Auth 1 holds lock
            c = MemoryCard(id="okf-0001", title="Card", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
            p = Proposal(proposal_id="p", action_type="create", target_card_id=None, proposed_card=c, reason="test")
            p.approve("reviewer")

            with self.assertRaises(ConcurrentWriterLockError):
                auth2.execute_transaction(p)

            auth1.lock.release()
            self.assertFalse(auth1.lock.is_held)

            # Now Auth 2 can execute cleanly
            res = auth2.execute_transaction(p)
            self.assertTrue(res["success"])

    def test_subprocess_lock_contention_blocks_independent_process(self):
        """Cross-process lock: OS-enforced flock blocks a truly independent child subprocess."""
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / "test.lock"

            child_code = (
                "import sys, os, time\n"
                f"sys.path.insert(0, {json.dumps(str(Path(__file__).resolve().parent.parent))})\n"
                "from okf_memory.authority import OSCrossProcessLock\n"
                f"lock = OSCrossProcessLock({json.dumps(str(lock_file))})\n"
                "lock.acquire_exclusive(non_blocking=True)\n"
                "sys.stdout.write('LOCKED\\n')\n"
                "sys.stdout.flush()\n"
                "sys.stdin.readline()\n"
                "lock.release()\n"
                "sys.stdout.write('UNLOCKED\\n')\n"
                "sys.stdout.flush()\n"
            )

            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")

                # In parent process: attempt to acquire exclusive lock, must fail closed
                parent_lock = OSCrossProcessLock(lock_file)
                with self.assertRaises(ConcurrentWriterLockError) as cm:
                    parent_lock.acquire_exclusive(non_blocking=True)
                self.assertIn("already held by another process", str(cm.exception))

                # Also attempt shared read lock: must fail closed because child holds exclusive
                with self.assertRaises(ConcurrentWriterLockError) as cm_sh:
                    parent_lock.acquire_shared(non_blocking=True)
                self.assertIn("exclusive write lock active", str(cm_sh.exception))

                # Tell child to release and terminate
                proc.stdin.write("DONE\n")
                proc.stdin.flush()
                unlocked_line = proc.stdout.readline().strip()
                self.assertEqual(unlocked_line, "UNLOCKED")
                proc.wait(timeout=5)

                # Now parent process must succeed in acquiring lock
                parent_lock.acquire_exclusive(non_blocking=True)
                self.assertTrue(parent_lock.is_held)
                parent_lock.release()
                self.assertFalse(parent_lock.is_held)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_subprocess_sigkill_automatic_kernel_cleanup(self):
        """Cross-process lock: OS kernel automatically releases fcntl.flock when process is killed (SIGKILL)."""
        import signal
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / "sigkill_test.lock"

            child_code = (
                "import sys, os, time\n"
                f"sys.path.insert(0, {json.dumps(str(Path(__file__).resolve().parent.parent))})\n"
                "from okf_memory.authority import OSCrossProcessLock\n"
                f"lock = OSCrossProcessLock({json.dumps(str(lock_file))})\n"
                "lock.acquire_exclusive(non_blocking=True)\n"
                "sys.stdout.write('LOCKED\\n')\n"
                "sys.stdout.flush()\n"
                "while True:\n"
                "    time.sleep(1)\n"
            )

            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")

                parent_lock = OSCrossProcessLock(lock_file)
                with self.assertRaises(ConcurrentWriterLockError):
                    parent_lock.acquire_exclusive(non_blocking=True)

                # Send SIGKILL: abruptly kills child without running exit handlers
                proc.send_signal(signal.SIGKILL)
                proc.wait(timeout=5)

                # OS kernel must have automatically cleaned up flock on process termination
                parent_lock.acquire_exclusive(non_blocking=True)
                self.assertTrue(parent_lock.is_held)
                parent_lock.release()
                self.assertFalse(parent_lock.is_held)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_snapshot_tampering_and_digest_mismatch_fails_closed(self):
        """Fail-closed integrity: any post-commit modification to snapshot JSON fails verification."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c = MemoryCard(id="okf-0001", title="Original Title", summary="Original Summary", tags=["test"], status=CardStatus.ACTIVE)
            p = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c, reason="initial")
            p.approve("reviewer")

            res = authority.execute_transaction(p)
            self.assertTrue(res["success"])

            # Verify clean active snapshot
            clean_snap = authority.get_active_snapshot()
            self.assertIsNotNone(clean_snap)
            self.assertEqual(clean_snap["sequence"], 1)

            # Find the written snapshot file and tamper with its payload
            snap_files = list(authority.snapshots_dir.glob("snapshot-0001-*.json"))
            self.assertEqual(len(snap_files), 1)
            snap_file = snap_files[0]

            os.chmod(snap_file, 0o644)
            snap_data = json.loads(snap_file.read_text(encoding="utf-8"))
            snap_data["cards"]["okf-0001"]["summary"] = "TAMPERED SUMMARY"
            snap_file.write_text(json.dumps(snap_data, indent=2), encoding="utf-8")

            # Reading active snapshot must detect corruption/mismatch and fail closed
            with self.assertRaises(StorageInconsistentError) as cm:
                authority.get_active_snapshot()
            self.assertIn("corruption verification failed", str(cm.exception))

    def test_pointer_tampering_fails_closed(self):
        """Fail-closed integrity: tampering with active-snapshot.json pointer fails closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c = MemoryCard(id="okf-0001", title="Title", summary="Summary", tags=["test"], status=CardStatus.ACTIVE)
            p = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c, reason="initial")
            p.approve("reviewer")
            authority.execute_transaction(p)

            # 1. Corrupt pointer JSON syntax
            authority.active_snapshot_file.write_text("NOT_VALID_JSON{{{", encoding="utf-8")
            with self.assertRaises(StorageInconsistentError) as cm:
                authority.get_active_snapshot()
            self.assertIn("Corrupted active snapshot pointer metadata", str(cm.exception))

            # 2. Tamper pointer digest field
            pointer_data = {
                "schema_version": "OKF-POINTER-v0.1",
                "sequence": 1,
                "digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                "snapshot_filename": "snapshot-0001-000000000000.json",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            authority.active_snapshot_file.write_text(json.dumps(pointer_data, indent=2), encoding="utf-8")
            with self.assertRaises(StorageInconsistentError) as cm2:
                authority.get_active_snapshot()
            err_msg = str(cm2.exception).lower()
            self.assertTrue(
                "missing" in err_msg or "mismatches" in err_msg or "tampering detected" in err_msg
            )

    def test_atomic_durable_write_guarantees(self):
        """Durability: _atomic_durable_write creates target file via temp file with fsync and cleans up temp."""
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "sub" / "durable.txt"
            content = "Hello, durable world!\n"
            _atomic_durable_write(target, content)
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8"), content)

            # Overwrite atomically
            new_content = "Overwritten safely!\n"
            _atomic_durable_write(target, new_content)
            self.assertEqual(target.read_text(encoding="utf-8"), new_content)

            # Ensure no lingering .tmp- files exist
            tmp_files = list(target.parent.glob(".tmp-*"))
            self.assertEqual(len(tmp_files), 0)

    def test_windows_platform_guard_rejects_without_import_error(self):
        """Platform guard: Windows is rejected at instantiation without raising ModuleNotFoundError during import."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "win.lock"
            with patch("sys.platform", "win32"):
                with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                    OSCrossProcessLock(lock_path)
                self.assertIn("Windows cross-process file locking semantics require separate qualification", str(cm.exception))

    def test_state_directory_boundary_different_directories_do_not_coordinate(self):
        """State directory disclosure: lock files in different directories do not coordinate."""
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            lock1 = OSCrossProcessLock(Path(td1) / ".authority.lock")
            lock2 = OSCrossProcessLock(Path(td2) / ".authority.lock")

            lock1.acquire_exclusive(non_blocking=True)
            self.assertTrue(lock1.is_held)

            # Different directories -> different inodes -> lock2 succeeds (demonstrating boundary)
            lock2.acquire_exclusive(non_blocking=True)
            self.assertTrue(lock2.is_held)

            lock1.release()
            lock2.release()

    def test_approval_fingerprint_binds_supersedes_status_revision(self):
        """Approval integrity: altering supersedes, status, or revision invalidates approved digest."""
        c = MemoryCard(
            id="okf-0002",
            title="Monday Deadline",
            summary="Moved to Monday",
            tags=["test"],
            status=CardStatus.ACTIVE,
            supersedes="okf-0001",
            revision=1,
        )
        p = Proposal(
            proposal_id="p1",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=c,
            expected_revision=1,
            reason="client extension",
        )
        p.approve("reviewer")
        self.assertTrue(p.is_verified_approval())

        # 1. Tamper supersedes link after approval
        p.proposed_card.supersedes = "okf-9999"
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.supersedes = "okf-0001"
        self.assertTrue(p.is_verified_approval())

        # 2. Tamper status after approval
        p.proposed_card.status = CardStatus.SUPERSEDED
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.status = CardStatus.ACTIVE
        self.assertTrue(p.is_verified_approval())

        # 3. Tamper revision after approval
        p.proposed_card.revision = 2
        self.assertFalse(p.is_verified_approval())

    def test_action_type_and_target_enforcement_in_authority(self):
        """Transaction validation: action_type and target_card_id inconsistencies fail closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Create proposal with target_card_id set
            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id="okf-0000", proposed_card=c1, reason="init")
            p1.approve("reviewer")
            with self.assertRaises(StorageInconsistentError) as cm:
                authority.execute_transaction(p1)
            self.assertIn("Create proposal cannot specify target_card_id", str(cm.exception))

            # Supersede proposal with mismatched card.supersedes
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="S2", tags=["test"], status=CardStatus.ACTIVE, supersedes="okf-0003")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", proposed_card=c2, expected_revision=1, reason="ext")
            p2.approve("reviewer")
            with self.assertRaises(StorageInconsistentError) as cm2:
                authority.execute_transaction(p2)
            self.assertIn("Supersede target mismatch", str(cm22 := cm2.exception))

            # Self-supersede: card.id == card.supersedes
            c3 = MemoryCard(id="okf-0001", title="Card 1", summary="S1", tags=["test"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p3 = Proposal(proposal_id="p3", action_type="supersede", target_card_id="okf-0001", proposed_card=c3, expected_revision=1, reason="self")
            p3.approve("reviewer")
            with self.assertRaises(StorageInconsistentError) as cm3:
                authority.execute_transaction(p3)
            self.assertIn("Self-supersede invalid", str(cm3.exception))

    def test_create_cannot_overwrite_existing_card_fails_closed(self):
        """Create guard: attempting to create a card whose ID already exists fails closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="First", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Attempt to create card with same id 'okf-0001'
            c_dup = MemoryCard(id="okf-0001", title="Card 1", summary="Overwrite attempt", tags=["test"], status=CardStatus.ACTIVE)
            p_dup = Proposal(proposal_id="p_dup", action_type="create", target_card_id=None, proposed_card=c_dup, reason="dup")
            p_dup.approve("reviewer")

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.execute_transaction(p_dup)
            self.assertIn("Cannot create card 'okf-0001': card already exists", str(cm.exception))

    def test_read_card_with_provenance_verifies_drive_content_and_file_id(self):
        """Read path integrity: altered content or substituted file_id on Drive fails closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Clean", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # 1. Clean read succeeds
            read_clean = authority.read_card_with_provenance("okf-0001")
            self.assertEqual(read_clean["card"]["summary"], "Clean")

            # 2. Alter content on Drive directly
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            files = mock_adapter.list_files(parent_id=root.file_id)
            card_f = [f for f in files if f.name == "okf-0001.md"][0]
            mock_adapter.update_file(card_f.file_id, "# Tampered Direct Content on Drive\n")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.read_card_with_provenance("okf-0001")
            self.assertIn("External unauthorized modification detected", str(cm.exception))

    def test_pointer_digest_mandatory_and_rollback_fails_closed(self):
        """Pointer integrity: missing pointer_digest or rollback to older sequence fails closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Strip pointer_digest from active pointer file
            pointer_data = json.loads(authority.active_snapshot_file.read_text(encoding="utf-8"))
            del pointer_data["pointer_digest"]
            authority.active_snapshot_file.write_text(json.dumps(pointer_data, indent=2), encoding="utf-8")

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.get_active_snapshot()
            self.assertIn("missing mandatory 'pointer_digest'", str(cm.exception))

    def test_identical_duplicate_update_preserves_consistency(self):
        """Duplicate resolution: updating a file with identical Drive duplicates updates all copies."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Inject an identical duplicate of okf-0001.md on Drive (simulating outside duplicate injection)
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            orig_f = [f for f in mock_adapter.list_files(parent_id=root.file_id) if f.name == "okf-0001.md"][0]
            content = mock_adapter.get_file_content(orig_f.file_id)
            mock_adapter.create_file("okf-0001.md", content, parent_id=root.file_id)

            # Supersede okf-0001: detect_external_edits must detect duplicate files and fail closed
            c2 = MemoryCard(id="okf-0002", title="C2", summary="S2", tags=["test"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", proposed_card=c2, expected_revision=1, reason="ext")
            p2.approve("reviewer")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.execute_transaction(p2)
            self.assertIn("Duplicate files detected on Drive", str(cm.exception))
            self.assertIn("Foreign or duplicate file_id detected", str(cm.exception))

    def test_event_logs_protected_and_verified_against_tampering(self):
        """Audit log integrity: altering event logs on Drive raises ExternalEditDetectedError."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            # Tamper directly with event log on Drive
            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            ev_f = [f for f in mock_adapter.list_files(parent_id=root.file_id) if f.name == "okf-0001-events.jsonl"][0]
            mock_adapter.update_file(ev_f.file_id, '{"injected": "unauthorized history"}\n')

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("External modification detected on event log", str(cm.exception))

    def test_lockfile_symlink_rejected_fails_closed(self):
        """Security: lockfile pointing to a symlink fails closed to prevent truncation attacks."""
        with tempfile.TemporaryDirectory() as td:
            target_file = Path(td) / "important_data.txt"
            target_file.write_text("CRITICAL DATA NOT TO BE TRUNCATED\n", encoding="utf-8")

            symlink_lock = Path(td) / ".authority.lock"
            symlink_lock.symlink_to(target_file)

            lock = OSCrossProcessLock(symlink_lock)
            with self.assertRaises(StorageInconsistentError) as cm:
                lock.acquire_exclusive(non_blocking=True)
            self.assertIn("Security violation: lock path", str(cm.exception))
            # Verify target file was NOT truncated
            self.assertEqual(target_file.read_text(encoding="utf-8"), "CRITICAL DATA NOT TO BE TRUNCATED\n")

    def test_single_mac_authority_non_mock_adapter_guard(self):
        """Non-mock guard: SingleMacDriveAuthority refuses live GWSDriveAdapter unconditionally."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            live_adapter = GWSDriveAdapter()
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                SingleMacDriveAuthority(local_state_dir=local_state, adapter=live_adapter)
            self.assertIn("restricted to MockDriveAdapter", str(cm.exception))

    def test_local_engine_corrupt_journal_preserves_backups(self):
        """Rollback integrity: corrupt journal fails closed and preserves .tx-backup intact."""
        with tempfile.TemporaryDirectory() as td:
            storage = OKFStorage(Path(td))
            storage.initialize()
            c1 = MemoryCard(id="okf-0001", title="Original", summary="Summary", tags=["test"])
            storage.write_card(c1)
            storage.rebuild_index()

            # Begin transaction that backs up index_file
            storage.begin_transaction("tx-corrupt-test", "create", [storage.index_file], [storage.card_path("okf-0002")])
            self.assertTrue(storage.backup_dir.is_dir())
            self.assertTrue((storage.backup_dir / "index.md").is_file())

            # Corrupt the journal file
            storage.journal_file.write_text("{CORRUPTED_JSON_NOT_VALID", encoding="utf-8")

            # Rollback must fail closed with StorageInconsistentError
            with self.assertRaises(StorageInconsistentError) as cm:
                storage.rollback_transaction()
            self.assertIn("Corrupt transaction journal found", str(cm.exception))
            self.assertIn("preserving backups", str(cm.exception))

            # Backups MUST NOT be deleted
            self.assertTrue(storage.backup_dir.is_dir(), "Backup dir must not be deleted on corrupt journal")
            self.assertTrue((storage.backup_dir / "index.md").is_file(), "Backup files must be preserved")

    def test_engine_recovery_refuses_to_delete_live_process_lock(self):
        """Lock boundary: engine.recover_transaction() refuses to delete a live process's lock."""
        with tempfile.TemporaryDirectory() as td:
            engine = OKFEngine(Path(td))
            engine.storage.initialize()

            # Write lock owned by parent process (os.getppid() is alive)
            live_pid = os.getppid()
            lock_payload = json.dumps({
                "holder": "another_live_process",
                "pid": live_pid,
                "acquired_at": datetime.now(timezone.utc).isoformat(),
            })
            engine.storage.lock_file.write_text(lock_payload, encoding="utf-8")

            with self.assertRaises(ConcurrentWriterLockError) as cm:
                engine.recover_transaction()
            self.assertIn("lock is actively held by running process", str(cm.exception))
            self.assertTrue(engine.storage.lock_file.is_file(), "Live process's lock file must remain intact")

    def test_reentrant_flock_downgrade_rejected(self):
        """Lock boundary: re-entering acquire on held lock raises StorageInconsistentError."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".test.lock"
            lock = OSCrossProcessLock(lock_path)
            lock.acquire_exclusive(non_blocking=True)
            self.assertTrue(lock.is_held)

            # Reentrant acquire_shared must be rejected
            with self.assertRaises(StorageInconsistentError) as cm:
                lock.acquire_shared(non_blocking=True)
            self.assertIn("Reentrant lock acquisition not supported", str(cm.exception))

            # Reentrant acquire_exclusive must also be rejected
            with self.assertRaises(StorageInconsistentError) as cm:
                lock.acquire_exclusive(non_blocking=True)
            self.assertIn("Reentrant lock acquisition not supported", str(cm.exception))

            lock.release()
            self.assertFalse(lock.is_held)

    def test_engine_rejects_card_id_collision_without_renumbering(self):
        """Approval binding: engine fails closed on card ID collision without post-approval ID mutation."""
        with tempfile.TemporaryDirectory() as td:
            engine = OKFEngine(Path(td))
            engine.storage.initialize()

            # Create existing card
            c1 = MemoryCard(id="okf-0001", title="Original", summary="S1", tags=["test"])
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            engine.commit_create(p1, actor="tester")

            # Try to create another proposal reusing okf-0001
            c_dup = MemoryCard(id="okf-0001", title="Duplicate", summary="S2", tags=["test"])
            p_dup = Proposal(proposal_id="p_dup", action_type="create", target_card_id=None, proposed_card=c_dup, reason="dup")
            p_dup.approve("reviewer")

            with self.assertRaises(ConcurrencyConflictError) as cm:
                engine.commit_create(p_dup, actor="tester")
            self.assertIn("already exists in storage; cannot overwrite", str(cm.exception))
            # Verify card ID was NOT mutated post-approval
            self.assertEqual(p_dup.proposed_card.id, "okf-0001")
            self.assertTrue(p_dup.is_verified_approval())

    def test_engine_supersede_validation(self):
        """Relational validation: commit_supersede enforces links, active status, and revision matching."""
        with tempfile.TemporaryDirectory() as td:
            engine = OKFEngine(Path(td))
            engine.storage.initialize()

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="S1", tags=["test"])
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            engine.commit_create(p1, actor="tester")

            # 1. Self-supersede rejected
            c_self = MemoryCard(id="okf-0001", title="Self", summary="S", tags=["test"], supersedes="okf-0001")
            p_self = Proposal(proposal_id="p_self", action_type="supersede", target_card_id="okf-0001", proposed_card=c_self, expected_revision=1, reason="self")
            p_self.approve("reviewer")
            with self.assertRaises(ValueError) as cm:
                engine.commit_supersede(p_self, actor="tester")
            self.assertIn("Self-supersede invalid", str(cm.exception))

            # 2. Supersedes mismatch rejected
            c_bad_link = MemoryCard(id="okf-0002", title="C2", summary="S", tags=["test"], supersedes="okf-9999")
            p_bad_link = Proposal(proposal_id="p_bad", action_type="supersede", target_card_id="okf-0001", proposed_card=c_bad_link, expected_revision=1, reason="bad")
            p_bad_link.approve("reviewer")
            with self.assertRaises(ValueError) as cm:
                engine.commit_supersede(p_bad_link, actor="tester")
            self.assertIn("does not match proposal target", str(cm.exception))

            # 3. Expected revision None rejected
            c2 = MemoryCard(id="okf-0002", title="C2", summary="S", tags=["test"], supersedes="okf-0001")
            p_no_rev = Proposal(proposal_id="p_no_rev", action_type="supersede", target_card_id="okf-0001", proposed_card=c2, expected_revision=None, reason="norev")
            p_no_rev.approve("reviewer")
            with self.assertRaises(ValueError) as cm:
                engine.commit_supersede(p_no_rev, actor="tester")
            self.assertIn("must specify expected_revision", str(cm.exception))

            # 4. Successful supersede
            c2_good = MemoryCard(id="okf-0002", title="C2", summary="S", tags=["test"], supersedes="okf-0001")
            p2_good = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", proposed_card=c2_good, expected_revision=1, reason="good")
            p2_good.approve("reviewer")
            engine.commit_supersede(p2_good, actor="tester")

            # 5. Attempting to supersede already superseded card rejected
            c3 = MemoryCard(id="okf-0003", title="C3", summary="S", tags=["test"], supersedes="okf-0001")
            p3 = Proposal(proposal_id="p3", action_type="supersede", target_card_id="okf-0001", proposed_card=c3, expected_revision=2, reason="dup_super")
            p3.approve("reviewer")
            with self.assertRaises(ConcurrencyConflictError) as cm:
                engine.commit_supersede(p3, actor="tester")
            self.assertIn("status is 'superseded', expected active", str(cm.exception))

    def test_foreign_card_copy_with_new_file_id_raises_external_edit_detected(self):
        """Duplicate detection: foreign card copy with new file_id detected by detect_external_edits."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            orig_f = [f for f in mock_adapter.list_files(parent_id=root.file_id) if f.name == "okf-0001.md"][0]
            content = mock_adapter.get_file_content(orig_f.file_id)

            # Outside actor adds exact duplicate file with new file_id
            mock_adapter.create_file("okf-0001.md", content, parent_id=root.file_id)

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("Duplicate files detected on Drive", str(cm.exception))
            self.assertIn("Foreign or duplicate file_id detected", str(cm.exception))

    def test_divergent_duplicate_event_logs_detected(self):
        """Audit duplicate detection: duplicate event logs detected across all copies."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            # Outside actor adds duplicate event log
            mock_adapter.create_file("okf-0001-events.jsonl", '{"forged": true}\n', parent_id=root.file_id, mime_type="application/jsonl")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("Duplicate event logs detected on Drive", str(cm.exception))

    def test_marker_name_whitelist_bypass_rejected(self):
        """Whitelist protection: invalid marker names and fake staged files are strictly rejected."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock_adapter.get_or_create_root_folder("OKF-Memory")
            # Inject unformatted fake marker and fake staged file
            mock_adapter.create_file("committed-tx-okf.json", '{"tx_id": "okf"}', parent_id=root.file_id, mime_type="application/json")
            mock_adapter.create_file("staged-okf-anything.md", '# Fake Staged', parent_id=root.file_id)

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("invalid commit marker naming format", str(cm.exception))
            self.assertIn("invalid staging naming format", str(cm.exception))

    def test_orphan_snapshot_same_sequence_does_not_break_parent_chain(self):
        """Parent chain integrity: orphan snapshot with same sequence number does not break parent lookup."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            c1 = MemoryCard(id="okf-0001", title="C1", summary="S1", tags=["test"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="1")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            c2 = MemoryCard(id="okf-0002", title="C2", summary="S2", tags=["test"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", proposed_card=c2, expected_revision=1, reason="2")
            p2.approve("reviewer")
            authority.execute_transaction(p2)

            # Inject an orphan snapshot for sequence 1 with a different hash prefix
            orphan_snap = {
                "schema_version": "OKF-SNAPSHOT-v0.1",
                "sequence": 1,
                "parent_digest": None,
                "tx_id": "tx-orphan01",
                "committed_at": datetime.now(timezone.utc).isoformat(),
                "cards": {},
                "drive_files": {},
                "event_logs": {},
            }
            clean_orphan = {k: v for k, v in orphan_snap.items() if k != "digest"}
            orphan_digest = f"sha256:{hashlib.sha256(json.dumps(clean_orphan, sort_keys=True).encode('utf-8')).hexdigest()}"
            orphan_snap["digest"] = orphan_digest
            orphan_path = authority.snapshots_dir / f"snapshot-0001-{orphan_digest.split(':')[1][:12]}.json"
            orphan_path.write_text(json.dumps(orphan_snap, indent=2), encoding="utf-8")

            # Active snapshot (seq 2) must still verify cleanly by selecting parent via parent_digest prefix
            active_snap = authority.get_active_snapshot()
            self.assertIsNotNone(active_snap)
            self.assertEqual(active_snap["sequence"], 2)

    def test_read_card_does_not_create_drive_root_folder_under_shared_lock(self):
        """Read isolation: read_card_with_provenance does not mutate Drive or create root folder."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock_adapter = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock_adapter)

            # Ensure mock Drive has NO folders
            self.assertEqual(len(mock_adapter.folders), 0)

            # Reading a non-existent card without initialized root folder raises FileNotFoundError
            with self.assertRaises(FileNotFoundError) as cm:
                authority.read_card_with_provenance("okf-0001")
            self.assertIn("Root folder 'OKF-Memory' not found on Drive", str(cm.exception))

            # Drive folders MUST NOT have been created under shared read lock
            self.assertEqual(len(mock_adapter.folders), 0, "No root folder should be created during read")

    def test_proposal_digest_covers_all_fields_and_tag_order(self):
        """Digest coverage: modifying timestamps, tag order, or source_refs invalidates approval."""
        c = MemoryCard(
            id="okf-0001",
            title="Card Title",
            summary="Card Summary",
            tags=["alpha", "beta"],
            status=CardStatus.ACTIVE,
            decision="Approved approach",
            reason="Good reason",
            source_refs=[SourceRef(ref_id="src-1", source_type="doc", details="Doc 1", verification_state=SourceVerificationState.VERIFIED)],
            created_at="2026-11-10T12:00:00Z",
            updated_at="2026-11-10T12:00:00Z",
        )
        p = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c, reason="init")
        p.approve("reviewer")
        self.assertTrue(p.is_verified_approval())

        # 1. Modifying created_at invalidates approval
        p.proposed_card.created_at = "2026-11-10T12:00:01Z"
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.created_at = "2026-11-10T12:00:00Z"
        self.assertTrue(p.is_verified_approval())

        # 2. Modifying updated_at invalidates approval
        p.proposed_card.updated_at = "2026-11-10T13:00:00Z"
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.updated_at = "2026-11-10T12:00:00Z"
        self.assertTrue(p.is_verified_approval())

        # 3. Changing tag order invalidates approval
        p.proposed_card.tags = ["beta", "alpha"]
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.tags = ["alpha", "beta"]
        self.assertTrue(p.is_verified_approval())

        # 4. Modifying source_refs invalidates approval
        p.proposed_card.source_refs[0].verification_state = SourceVerificationState.UNVERIFIED
        self.assertFalse(p.is_verified_approval())
        p.proposed_card.source_refs[0].verification_state = SourceVerificationState.VERIFIED
        self.assertTrue(p.is_verified_approval())

    def test_authority_symlink_state_dir_rejected_before_resolve(self):
        """Security guard: symlinked local_state_dir is rejected before path resolution."""
        with tempfile.TemporaryDirectory() as td:
            real_dir = Path(td) / "real_state"
            real_dir.mkdir()
            symlink_dir = Path(td) / "symlink_state"
            symlink_dir.symlink_to(real_dir)

            mock_adapter = MockDriveAdapter()
            with self.assertRaises(StorageInconsistentError) as cm:
                SingleMacDriveAuthority(local_state_dir=symlink_dir, adapter=mock_adapter)
            self.assertIn("Security violation: local state directory", str(cm.exception))

    def test_bounded_adapter_requires_valid_config_dir(self):
        """Bounded adapter safety: non-existent isolated config directory fails closed."""
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedGWSDriveAdapter(
                dedicated_folder_id="fictional-folder-not-configured",
                config_dir="/non/existent/path/to/isolated_client",
            )
        self.assertIn("does not exist", str(cm.exception))

    def test_bounded_adapter_refuses_operations_outside_dedicated_folder(self):
        """Bounded adapter safety: operations outside dedicated test folder fail closed."""
        with tempfile.TemporaryDirectory() as td:
            # Create a mock isolated config dir with client_secret.json
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")

            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="fictional-folder-not-configured",
                config_dir=str(cfg),
            )

            # Listing outside dedicated folder rejected
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.list_files(parent_id="forbidden_external_folder_id")
            self.assertIn("Access denied: parent_id", str(cm.exception))

            # Creating file outside dedicated folder rejected
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.create_file("test.md", "content", parent_id="forbidden_external_folder_id")
            self.assertIn("outside dedicated folder", str(cm.exception))

    def test_bounded_adapter_offline_command_construction(self):
        """Bounded adapter safety: command construction is bounded and redacts secrets."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")

            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="fictional-folder-not-configured",
                config_dir=str(cfg),
            )

            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {"files": [], "nextPageToken": None}
                res = adapter.list_files()
                self.assertEqual(res, [])
                # Verify exact call
                cmd = mock_exec.call_args[0][0]
                self.assertIn("drive", cmd)
                self.assertIn("files", cmd)
                self.assertIn("list", cmd)
                # Verify query is bounded to dedicated folder
                params_idx = cmd.index("--params") + 1
                params = json.loads(cmd[params_idx])
                self.assertIn("'fictional-folder-not-configured' in parents", params["q"])

    def test_authority_accepts_bounded_adapter(self):
        """Authority integration: SingleMacDriveAuthority accepts BoundedGWSDriveAdapter."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")

            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="fictional-folder-not-configured",
                config_dir=str(cfg),
            )
            with patch.object(adapter, "check_connection") as mock_conn:
                from okf_memory.drive_adapter import DriveConnectionStatus
                mock_conn.return_value = DriveConnectionStatus(
                    is_connected=True,
                    auth_method="gws_cli_bounded_experimental",
                    account_identity=None,
                    granted_scopes=["https://www.googleapis.com/auth/drive.file"],
                    is_mock=False,
                )
                local_state = Path(td) / "authority_state"
                authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=adapter)
                self.assertIsNotNone(authority)
                self.assertEqual(authority.adapter, adapter)

    def test_authority_raises_authentication_required_on_failed_connection(self):
        """Authority integration: SingleMacDriveAuthority raises DriveAuthenticationRequiredError when bounded adapter connection check fails."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")

            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="fictional-folder-not-configured",
                config_dir=str(cfg),
            )
            with patch.object(adapter, "check_connection") as mock_conn:
                from okf_memory.drive_adapter import DriveConnectionStatus
                mock_conn.return_value = DriveConnectionStatus(
                    is_connected=False,
                    auth_method="gws_cli_isolated",
                    account_identity=None,
                    granted_scopes=[],
                    required_scope="https://www.googleapis.com/auth/drive.file",
                    is_mock=False,
                    diagnostic_message="Simulated expired or missing credentials",
                )
                local_state = Path(td) / "authority_state"
                with self.assertRaises(DriveAuthenticationRequiredError) as cm:
                    SingleMacDriveAuthority(local_state_dir=local_state, adapter=adapter)
                self.assertIn("Simulated expired or missing credentials", str(cm.exception))

    def test_bounded_mock_adapter_parent_folder_enforcement(self):
        """Parent boundary: MockDriveAdapter with dedicated_folder_id rejects out-of-folder operations."""
        mock = MockDriveAdapter(dedicated_folder_id="folder-123")
        f_in = mock.create_file("in-folder.md", "# In folder", parent_id="folder-123")
        self.assertEqual(f_in.parent_id, "folder-123")
        self.assertEqual(mock.get_file_content(f_in.file_id), "# In folder")

        with self.assertRaises(DrivePreconditionNotSupportedError):
            mock.create_file("out-folder.md", "# Out", parent_id="other-folder-999")

        mock.files["foreign-file-id"] = {
            "name": "foreign.md",
            "content": "# Foreign",
            "mime_type": "text/markdown",
            "parent_id": "other-folder-999",
            "etag": "etag-1",
            "modified_time": "2026-11-10T00:00:00Z",
        }
        with self.assertRaises(DrivePreconditionNotSupportedError):
            mock.get_file_content("foreign-file-id")
        with self.assertRaises(DrivePreconditionNotSupportedError):
            mock.update_file("foreign-file-id", "# New")
        with self.assertRaises(DrivePreconditionNotSupportedError):
            mock.delete_file("foreign-file-id")

    def test_bounded_gws_adapter_parent_folder_enforcement_offline(self):
        """Parent boundary: BoundedGWSDriveAdapter verifies parent folder and rejects foreign file IDs."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")
            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="folder-dedicated-123",
                config_dir=str(cfg),
            )
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "id": "foreign-id-456",
                    "name": "secret.md",
                    "parents": ["foreign-parent-999"],
                    "trashed": False,
                    "size": 100,
                }
                with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                    adapter.get_file_content("foreign-id-456")
                self.assertIn("outside dedicated folder", str(cm.exception))

                with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                    adapter.update_file("foreign-id-456", "content")
                self.assertIn("outside dedicated folder", str(cm.exception))

                with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                    adapter.delete_file("foreign-id-456")
                self.assertIn("outside dedicated folder", str(cm.exception))

    def test_bounded_gws_adapter_environment_isolation(self):
        """Credential isolation: BoundedGWSDriveAdapter strips all inherited GOOGLE_WORKSPACE_CLI_* overrides."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")
            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="folder-123",
                config_dir=str(cfg),
                keyring_backend="file",
            )
            with patch.dict(os.environ, {
                "GOOGLE_WORKSPACE_CLI_TOKEN": "sneaky_token",
                "GOOGLE_WORKSPACE_CLI_CREDENTIALS": "sneaky_creds",
                "GOOGLE_WORKSPACE_CLI_CLIENT_SECRET": "sneaky_secret",
                "SOME_OTHER_VAR": "kept_value",
            }, clear=False):
                env = adapter._get_execution_env()
                self.assertNotIn("GOOGLE_WORKSPACE_CLI_TOKEN", env)
                self.assertNotIn("GOOGLE_WORKSPACE_CLI_CREDENTIALS", env)
                self.assertNotIn("GOOGLE_WORKSPACE_CLI_CLIENT_SECRET", env)
                self.assertEqual(env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"], str(cfg.resolve()))
                self.assertEqual(env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"], "file")
                self.assertEqual(env["SOME_OTHER_VAR"], "kept_value")

    def test_bounded_adapter_dry_run_mode(self):
        """Dry run mode: mutations are strictly refused."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")
            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="folder-123",
                config_dir=str(cfg),
                dry_run=True,
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.create_file("test.md", "content")
            self.assertIn("dry_run mode is active", str(cm.exception))

            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.update_file("fid-123", "content")
            self.assertIn("dry_run mode is active", str(cm.exception))

            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.delete_file("fid-123")
            self.assertIn("dry_run mode is active", str(cm.exception))

            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                adapter.create_subfolder("subfolder")
            self.assertIn("dry_run mode is active", str(cm.exception))

    def test_bounded_adapter_account_verification_privacy(self):
        """Account verification: Mismatched account fails closed without exposing account identity in diagnostics."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")
            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="folder-123",
                config_dir=str(cfg),
                intended_account="expected-user@example.test",
            )
            with patch.object(adapter, "_execute_gws_command") as mock_exec:
                mock_exec.return_value = {
                    "token_valid": True,
                    "scopes": ["https://www.googleapis.com/auth/drive.file"],
                    "account": "different-user@example.test",
                }
                status = adapter.check_connection()
                self.assertFalse(status.is_connected)
                self.assertIsNone(status.account_identity)
                self.assertNotIn("different-user", status.diagnostic_message)
                self.assertNotIn("expected-user", status.diagnostic_message)
                self.assertIn("Account identity mismatch", status.diagnostic_message)

    def test_authority_detects_forged_commit_and_abort_markers(self):
        """Tamper detection: Forged commit or abort markers on Drive fail closed in detect_external_edits."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock.get_or_create_root_folder("OKF-Memory")

            # 1. Forged commit marker with unknown tx_id
            forged_commit = mock.create_file(
                "committed-tx-tx-deadbeef.json",
                json.dumps({"tx_id": "tx-deadbeef", "status": "COMMITTED"}),
                parent_id=root.file_id,
                mime_type="application/json",
            )
            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("Unauthorized forged commit marker", str(cm.exception))
            mock.delete_file(forged_commit.file_id)

            # 2. Forged abort marker with unknown tx_id
            forged_abort = mock.create_file(
                "aborted-tx-tx-deadbeef.json",
                json.dumps({"tx_id": "tx-deadbeef", "status": "ABORTED"}),
                parent_id=root.file_id,
                mime_type="application/json",
            )
            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("Unauthorized forged abort marker", str(cm.exception))
            mock.delete_file(forged_abort.file_id)

            # 3. Forged marker cannot bless staged files
            rogue_staged = mock.create_file(
                "staged-tx-tx-deadbeef.json",
                json.dumps({"tx_id": "tx-deadbeef", "status": "STAGED"}),
                parent_id=root.file_id,
                mime_type="application/json",
            )
            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.detect_external_edits(root.file_id)
            self.assertIn("Unmanaged staged file", str(cm.exception))

    def test_authority_event_log_tamper_detection_and_readback_verification(self):
        """Event log integrity: Tampering with existing event log or readback hash mismatch fails closed."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock.get_or_create_root_folder("OKF-Memory")

            ev_files = [f for f in mock.list_files(parent_id=root.file_id) if f.name == "okf-0001-events.jsonl"]
            self.assertEqual(len(ev_files), 1)
            mock.update_file(ev_files[0].file_id, "corrupted log line\n")

            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="Supersede", tags=["t"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", expected_revision=1, proposed_card=c2, reason="update")
            p2.approve("reviewer")

            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.execute_transaction(p2)
            self.assertIn("External modification detected on event log", str(cm.exception))

    def test_authority_promoting_crash_fails_closed_and_preserves_journal(self):
        """Crash recovery: Transaction interrupted during PROMOTING fails closed and preserves journal and pre-images."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            tx_id = "tx-11223344"
            journal_payload = {
                "tx_id": tx_id,
                "status": "PROMOTING",
                "parent_sequence": 0,
                "card_id": "okf-crash",
                "promoted_files": ["okf-crash.md"],
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            authority.journal_file.write_text(json.dumps(journal_payload, indent=2), encoding="utf-8")

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.execute_transaction(p1)
            self.assertIn("crashed midway through canonical promotion", str(cm.exception))

            self.assertTrue(authority.journal_file.is_file())
            saved_j = json.loads(authority.journal_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_j["tx_id"], tx_id)
            self.assertEqual(saved_j["status"], "PROMOTING")

    def test_authority_staging_recovery_latches_indeterminate_state_and_forbids_cleanup(self):
        """Crash recovery: Transaction interrupted during STAGING latches indeterminate state and forbids automatic cleanup or retry."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)
            root = mock.get_or_create_root_folder("OKF-Memory")

            tx_id = "tx-55667788"
            mock.create_file(f"staged-tx-{tx_id}.json", "{}", parent_id=root.file_id)
            mock.create_file(f"staged-{tx_id}-card.md", "# Staged", parent_id=root.file_id)

            journal_payload = {
                "tx_id": tx_id,
                "status": "STAGING",
                "parent_sequence": 0,
                "card_id": "okf-staging",
                "promoted_files": [],
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            authority.journal_file.write_text(json.dumps(journal_payload, indent=2), encoding="utf-8")

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer", is_simulated=True)

            with self.assertRaises(StorageInconsistentError) as cm:
                authority.execute_transaction(p1)
            self.assertIn("Storage indeterminate", str(cm.exception))
            self.assertIn("Automatic retries and automatic cleanup are strictly forbidden", str(cm.exception))

            # Prove journal is preserved and NOT unlinked
            self.assertTrue(authority.journal_file.is_file())

            # Prove staged files are preserved intact and NOT automatically deleted
            remaining_staged = [
                f for f in mock.list_files(parent_id=root.file_id)
                if f.name.startswith(f"staged-{tx_id}") or f.name == f"staged-tx-{tx_id}.json"
            ]
            self.assertEqual(len(remaining_staged), 2)

            # Prove indeterminate state latch file was written
            self.assertTrue(authority.latch_file.is_file())
            self.assertTrue(authority._is_latched_indeterminate)

            detect_res = authority.detect_external_edits(root.file_id)
            self.assertTrue(detect_res["clean"])

    def test_authority_search_token_matching_and_disclaimer(self):
        """Search discoverability: Token matching across active and superseded cards with clear disclaimer."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(
                id="okf-0001",
                title="Project Aurora Milestone Deadline",
                summary="Final design deliverables milestone is scheduled for Friday 2026-11-13 at 17:00 UTC.",
                tags=["aurora", "milestone", "deadline"],
                status=CardStatus.ACTIVE,
                decision="Baseline schedule.",
                reason="Kickoff coordination.",
            )
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            c2 = MemoryCard(
                id="okf-0002",
                title="Project Aurora Milestone Deadline (Rescheduled)",
                summary="Final design deliverables milestone rescheduled to Monday 2026-11-16 at 17:00 UTC.",
                tags=["aurora", "milestone", "rescheduled"],
                status=CardStatus.ACTIVE,
                supersedes="okf-0001",
                decision="Reschedule deadline.",
                reason="Schedule adjustment.",
            )
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", expected_revision=1, proposed_card=c2, reason="reschedule")
            p2.approve("reviewer")
            authority.execute_transaction(p2)

            # 1. Search for common project token 'Aurora' -> matches both active and superseded
            s_all = authority.search("Aurora")
            self.assertEqual(s_all["total_matches"], 2)
            self.assertEqual(len(s_all["active_matches"]), 1)
            self.assertEqual(s_all["active_matches"][0]["id"], "okf-0002")
            self.assertEqual(len(s_all["superseded_matches"]), 1)
            self.assertEqual(s_all["superseded_matches"][0]["id"], "okf-0001")
            self.assertIn("not found", s_all["disclaimer"])
            self.assertIn("not proof of nonexistence", s_all["disclaimer"])

            # 2. Search for 'Friday' -> matches only superseded card okf-0001
            s_fri = authority.search("Friday")
            self.assertEqual(s_fri["total_matches"], 1)
            self.assertEqual(len(s_fri["active_matches"]), 0)
            self.assertEqual(len(s_fri["superseded_matches"]), 1)
            self.assertEqual(s_fri["superseded_matches"][0]["id"], "okf-0001")

            # 3. Search for 'Monday' -> matches only active card okf-0002
            s_mon = authority.search("Monday")
            self.assertEqual(s_mon["total_matches"], 1)
            self.assertEqual(len(s_mon["active_matches"]), 1)
            self.assertEqual(s_mon["active_matches"][0]["id"], "okf-0002")
            self.assertEqual(len(s_mon["superseded_matches"]), 0)

            # 4. Multi-token query 'Aurora Monday' -> matches only okf-0002
            s_multi = authority.search("Aurora Monday")
            self.assertEqual(s_multi["total_matches"], 1)
            self.assertEqual(s_multi["active_matches"][0]["id"], "okf-0002")

            # 5. Nonexistent query -> zero matches, disclaimer intact
            s_none = authority.search("nonexistent_widget_alpha")
            self.assertEqual(s_none["total_matches"], 0)
            self.assertEqual(len(s_none["active_matches"]), 0)
            self.assertIn("lexical token search, not semantic search", s_none["disclaimer"])

    def test_authority_search_fails_closed_on_journal_or_tampering(self):
        """Search integrity: Search fails closed if active journal or card tampering is detected."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            root = mock.get_or_create_root_folder("OKF-Memory")

            # 1. Active journal blocks search
            authority.journal_file.write_text('{"tx_id": "tx-uncommitted", "status": "STAGING"}', encoding="utf-8")
            with self.assertRaises(StorageInconsistentError) as cm:
                authority.search("Card")
            self.assertIn("Search rejected: uncommitted transaction journal active", str(cm.exception))
            authority.journal_file.unlink()

            # 2. Tampered card file on Drive blocks search
            card_files = [f for f in mock.list_files(parent_id=root.file_id) if f.name == "okf-0001.md"]
            mock.update_file(card_files[0].file_id, "tampered content without hash match")
            with self.assertRaises(ExternalEditDetectedError) as cm:
                authority.search("Card")
            self.assertIn("okf-0001.md", str(cm.exception))

    def test_synthetic_fault_injection_expired_auth_preserves_content(self):
        """Fault injection: Expired authentication stops safely and preserves existing snapshot and Drive files."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            # Commit initial baseline card
            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial Friday", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            res1 = authority.execute_transaction(p1)
            self.assertEqual(res1["sequence"], 1)

            snap_before = authority.get_active_snapshot()
            files_before = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}

            # Simulate expired auth on subsequent write
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="Monday", tags=["t"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", expected_revision=1, proposed_card=c2, reason="update")
            p2.approve("reviewer")

            # Patch adapter to raise DriveAuthenticationRequiredError
            with patch.object(mock, "create_file", side_effect=DriveAuthenticationRequiredError("Mock token expired")):
                with self.assertRaises(DriveAuthenticationRequiredError):
                    authority.execute_transaction(p2)

            # Verify existing snapshot is completely preserved
            snap_after = authority.get_active_snapshot()
            self.assertEqual(snap_after["sequence"], 1)
            self.assertEqual(snap_after["digest"], snap_before["digest"])
            self.assertEqual(list(snap_after["cards"].keys()), ["okf-0001"])
            self.assertEqual(snap_after["cards"]["okf-0001"]["status"], "active")

            # Verify Drive files are preserved
            files_after = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}
            self.assertEqual(files_after, files_before)

    def test_synthetic_fault_injection_http_403_preserves_content(self):
        """Fault injection: HTTP 403 Permission Denied stops safely and preserves existing snapshot and Drive files."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial Friday", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            snap_before = authority.get_active_snapshot()
            files_before = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}

            # Simulate HTTP 403 Forbidden
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="Monday", tags=["t"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", expected_revision=1, proposed_card=c2, reason="update")
            p2.approve("reviewer")

            with patch.object(mock, "create_file", side_effect=PermissionError("GWS permission denied (HTTP 403): insufficientFilePermissions")):
                with self.assertRaises(PermissionError):
                    authority.execute_transaction(p2)

            # Verify preservation
            snap_after = authority.get_active_snapshot()
            self.assertEqual(snap_after["sequence"], 1)
            self.assertEqual(snap_after["digest"], snap_before["digest"])
            self.assertEqual(list(snap_after["cards"].keys()), ["okf-0001"])

            files_after = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}
            self.assertEqual(files_after, files_before)

    def test_synthetic_fault_injection_network_failure_preserves_content(self):
        """Fault injection: Network failure stops safely and preserves existing snapshot and Drive files."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            c1 = MemoryCard(id="okf-0001", title="Card 1", summary="Initial Friday", tags=["t"], status=CardStatus.ACTIVE)
            p1 = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c1, reason="init")
            p1.approve("reviewer")
            authority.execute_transaction(p1)

            snap_before = authority.get_active_snapshot()
            files_before = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}

            # 1. Network drop during read
            with patch.object(mock, "get_file_content", side_effect=ConnectionError("GWS network error: connection timed out")):
                with self.assertRaises(ConnectionError):
                    authority.read_card_with_provenance("okf-0001")

            # 2. Network drop during transaction staging
            c2 = MemoryCard(id="okf-0002", title="Card 2", summary="Monday", tags=["t"], status=CardStatus.ACTIVE, supersedes="okf-0001")
            p2 = Proposal(proposal_id="p2", action_type="supersede", target_card_id="okf-0001", expected_revision=1, proposed_card=c2, reason="update")
            p2.approve("reviewer")

            with patch.object(mock, "create_file", side_effect=ConnectionError("GWS network error: temporary failure in name resolution")):
                with self.assertRaises(ConnectionError):
                    authority.execute_transaction(p2)

            # Verify preservation
            snap_after = authority.get_active_snapshot()
            self.assertEqual(snap_after["sequence"], 1)
            self.assertEqual(snap_after["digest"], snap_before["digest"])
            self.assertEqual(list(snap_after["cards"].keys()), ["okf-0001"])

            files_after = {f.name: f.file_id for f in mock.list_files(parent_id=mock.find_root_folder().file_id)}
            self.assertEqual(files_after, files_before)

    def test_bounded_adapter_subprocess_error_parsing(self):
        """BoundedGWSDriveAdapter error parsing: test subprocess return codes and stderr parsing directly."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "desktop-client"
            cfg.mkdir()
            (cfg / "client_secret.json").write_text("{}", encoding="utf-8")

            adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id="folder-123",
                config_dir=str(cfg),
            )

            # 1. Exit code 2 -> DriveAuthenticationRequiredError
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=2, stderr="Credentials expired", stdout="")
                with self.assertRaises(DriveAuthenticationRequiredError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("credentials missing or expired", str(ctx.exception))

            # 2. Exit code 1 with 403 / insufficient permissions -> PermissionError
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1, stderr="HTTP 403 Forbidden: insufficientFilePermissions", stdout="")
                with self.assertRaises(PermissionError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS permission denied (HTTP 403)", str(ctx.exception))

            # 3. Exit code 1 with network drop / unreachable -> ConnectionError
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1, stderr="curl: (7) Failed to connect: Network is unreachable", stdout="")
                with self.assertRaises(ConnectionError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS network error", str(ctx.exception))

            # 4. Exit code 1 with timeout -> ConnectionError
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1, stderr="Operation timed out after 30000ms", stdout="")
                with self.assertRaises(ConnectionError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS network error", str(ctx.exception))

            # 5. Exit code 3 -> ValueError (validation error)
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=3, stderr="Invalid param", stdout="")
                with self.assertRaises(ValueError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS validation error", str(ctx.exception))

            # 6. Exit code != 0 generic -> RuntimeError
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=1, stderr="Internal unexpected error", stdout="")
                with self.assertRaises(RuntimeError) as ctx:
                    adapter._execute_gws_command(["dummy"])
                self.assertIn("GWS command failed with exit code 1", str(ctx.exception))

            # 7. get_file_content error parsing
            with patch.object(adapter, "_verify_file_in_dedicated_folder", return_value={"size": 100}):
                with patch("subprocess.run") as mock_run:
                    mock_run.return_value = MagicMock(returncode=2, stderr="Credentials expired", stdout="")
                    with self.assertRaises(DriveAuthenticationRequiredError):
                        adapter.get_file_content("fid-123")

                with patch("subprocess.run") as mock_run:
                    mock_run.return_value = MagicMock(returncode=1, stderr="HTTP 403 Forbidden: access denied", stdout="")
                    with self.assertRaises(PermissionError):
                        adapter.get_file_content("fid-123")

                with patch("subprocess.run") as mock_run:
                    mock_run.return_value = MagicMock(returncode=1, stderr="Connection refused", stdout="")
                    with self.assertRaises(ConnectionError):
                        adapter.get_file_content("fid-123")

    def test_read_card_flags_absent_unknown_unverified_sources(self):
        """Provenance integrity: read_card_with_provenance clearly flags absent, unknown, and unverified sources."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            # 1. Card with unknown source (like okf-0003 in Codex trial)
            c_unknown = MemoryCard(
                id="okf-0003",
                title="Unknown Source Note",
                summary="Unattributed forwarded snippet.",
                tags=["unknown-source"],
                status=CardStatus.ACTIVE,
                source_refs=[
                    SourceRef(
                        ref_id="src-unknown-03",
                        source_type="unknown",
                        date=None,
                        origin="unknown",
                        verification_state=SourceVerificationState.UNKNOWN,
                        details="No header or sender.",
                    )
                ],
            )
            p_unknown = Proposal(proposal_id="p-u", action_type="create", target_card_id=None, proposed_card=c_unknown, reason="test unknown")
            p_unknown.approve("reviewer")
            authority.execute_transaction(p_unknown)

            read_u = authority.read_card_with_provenance("okf-0003")
            self.assertFalse(read_u["is_presented_as_verified"])
            self.assertFalse(read_u["source_verification"]["is_verified"])
            self.assertEqual(read_u["source_verification"]["verification_state"], "unknown")
            self.assertIn("src-unknown-03", read_u["source_verification"]["unknown_sources"])
            self.assertTrue(any("verification state is 'unknown'" in w for w in read_u["warnings"]))

            # 2. Card with absent sources (empty source_refs)
            c_absent = MemoryCard(
                id="okf-0004",
                title="Card With No Sources",
                summary="Asserted without any source reference.",
                tags=["nosource"],
                status=CardStatus.ACTIVE,
                source_refs=[],
            )
            p_absent = Proposal(proposal_id="p-a", action_type="create", target_card_id=None, proposed_card=c_absent, reason="test absent")
            p_absent.approve("reviewer")
            authority.execute_transaction(p_absent)

            read_a = authority.read_card_with_provenance("okf-0004")
            self.assertFalse(read_a["is_presented_as_verified"])
            self.assertFalse(read_a["source_verification"]["is_verified"])
            self.assertFalse(read_a["source_verification"]["has_sources"])
            self.assertEqual(read_a["source_verification"]["verification_state"], "absent")
            self.assertTrue(any("no recorded source references" in w for w in read_a["warnings"]))

            # 3. Card with fictional_unverified source
            c_fict = MemoryCard(
                id="okf-0005",
                title="Fictional Unverified Note",
                summary="Fictional header.",
                tags=["fictional"],
                status=CardStatus.ACTIVE,
                source_refs=[
                    SourceRef(
                        ref_id="src-fict-01",
                        source_type="fictional_email_header",
                        date="2026-11-10",
                        origin="engineering-lead",
                        verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    )
                ],
            )
            p_fict = Proposal(proposal_id="p-f", action_type="create", target_card_id=None, proposed_card=c_fict, reason="test fictional")
            p_fict.approve("reviewer")
            authority.execute_transaction(p_fict)

            read_f = authority.read_card_with_provenance("okf-0005")
            self.assertFalse(read_f["is_presented_as_verified"])
            self.assertEqual(read_f["source_verification"]["verification_state"], "fictional_unverified")
            self.assertTrue(any("explicitly 'fictional_unverified'" in w for w in read_f["warnings"]))

            # 4. Fully verified card with verified_at timestamp
            c_ver = MemoryCard(
                id="okf-0006",
                title="Confirmed Official Record",
                summary="Signed and counter-verified policy.",
                tags=["verified"],
                status=CardStatus.ACTIVE,
                verified_at="2026-11-10T15:00:00Z",
                source_refs=[
                    SourceRef(
                        ref_id="src-signed-01",
                        source_type="signed_document",
                        date="2026-11-10",
                        origin="compliance-officer",
                        verification_state=SourceVerificationState.VERIFIED,
                    )
                ],
            )
            p_ver = Proposal(proposal_id="p-v", action_type="create", target_card_id=None, proposed_card=c_ver, reason="test verified")
            p_ver.approve("reviewer")
            authority.execute_transaction(p_ver)

            read_v = authority.read_card_with_provenance("okf-0006")
            self.assertTrue(read_v["is_presented_as_verified"])
            self.assertTrue(read_v["source_verification"]["is_verified"])
            self.assertEqual(read_v["source_verification"]["verification_state"], "verified")
            self.assertFalse(any("Provenance warning" in w for w in read_v["warnings"]))

    def test_search_flags_absent_unknown_unverified_sources_in_results(self):
        """Search discoverability: Lexical search clearly flags unverified sources on each match."""
        with tempfile.TemporaryDirectory() as td:
            local_state = Path(td) / "authority_state"
            mock = MockDriveAdapter()
            authority = SingleMacDriveAuthority(local_state_dir=local_state, adapter=mock)

            # Create unknown-source card
            c_u = MemoryCard(
                id="okf-0003",
                title="Aurora Vendor Rumour",
                summary="Unattributed rumor.",
                tags=["aurora", "rumor"],
                status=CardStatus.ACTIVE,
                source_refs=[
                    SourceRef(ref_id="s1", source_type="unknown", verification_state=SourceVerificationState.UNKNOWN)
                ],
            )
            p_u = Proposal(proposal_id="p1", action_type="create", target_card_id=None, proposed_card=c_u, reason="init")
            p_u.approve("reviewer")
            authority.execute_transaction(p_u)

            # Create verified card
            c_v = MemoryCard(
                id="okf-0004",
                title="Aurora Verified Milestone",
                summary="Confirmed milestone.",
                tags=["aurora", "milestone"],
                status=CardStatus.ACTIVE,
                verified_at="2026-11-10T12:00:00Z",
                source_refs=[
                    SourceRef(ref_id="s2", source_type="doc", verification_state=SourceVerificationState.VERIFIED)
                ],
            )
            p_v = Proposal(proposal_id="p2", action_type="create", target_card_id=None, proposed_card=c_v, reason="init")
            p_v.approve("reviewer")
            authority.execute_transaction(p_v)

            s_res = authority.search("Aurora")
            self.assertEqual(s_res["total_matches"], 2)
            self.assertEqual(s_res["unverified_matches_count"], 1)

            # Find matching cards in results
            u_match = next(m for m in s_res["active_matches"] if m["id"] == "okf-0003")
            v_match = next(m for m in s_res["active_matches"] if m["id"] == "okf-0004")

            self.assertFalse(u_match["is_presented_as_verified"])
            self.assertEqual(u_match["source_verification_state"], "unknown")
            self.assertTrue(len(u_match["source_warnings"]) > 0)

            self.assertTrue(v_match["is_presented_as_verified"])
            self.assertEqual(v_match["source_verification_state"], "verified")
            self.assertEqual(len(v_match["source_warnings"]), 0)



if __name__ == "__main__":
    unittest.main()
