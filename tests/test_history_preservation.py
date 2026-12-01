"""Tests for exact pre-correction card content preservation and traceable history in Google Drive.

Verifies:
1. Exact prior content archived to immutable revision artifact before predecessor is overwritten.
2. Readback verification of archive bytes and hash before any predecessor modification.
3. Traceable history read API with explicit HASH_MATCHED_ARCHIVE, CURRENT_HEAD, UNAVAILABLE, and CORRUPTED states.
4. Handling of multiple corrections in sequence (chains).
5. Archive failure before overwrite prevents predecessor modification (zero partial mutation).
6. Archive readback failure prevents predecessor modification.
7. Conservative retry: matching existing archive reused without silent overwrite.
8. Conflicting archive content fails closed (rejects silent overwrite).
9. Duplicate archive files on Drive fail closed.
10. Tampered history artifact detected by detect_external_edits.
11. Reconstruction view detects history artifacts without local state.
"""

import os
import re
import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    Proposal,
    ApprovalRecord,
    StorageInconsistentError,
    ExternalEditDetectedError,
)
from okf_memory.drive_adapter import MockDriveAdapter, DriveFileInfo
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.secretary import AISecretary
from okf_memory.reconstruction import DriveMemoryReconstructor


class TestHistoryPreservation(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name)
        self.adapter = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=self.adapter,
            drive_folder_name="Test-OKF-Memory",
        )
        self.root_folder = self.adapter.get_or_create_root_folder("Test-OKF-Memory")
        self.secretary = AISecretary(
            authority=self.authority,
            agent_name="ai_secretary_history_test",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_initial_card(self, card_id: str = "okf-0001", fee: str = "$4,500/month") -> MemoryCard:
        card = MemoryCard(
            id=card_id,
            title="Contract Renewal - Apex Retail",
            summary=f"Apex Retail approved contract renewal at {fee} starting Dec 1, 2026.",
            tags=["contract", "renewal", "customer:apex"],
            status=CardStatus.ACTIVE,
            decision=f"Approved retainer at {fee}",
            reason="Customer agreement confirmation",
            source_refs=[
                SourceRef(
                    ref_id="msg-001",
                    source_type="gmail_message",
                    date="2026-11-10T10:00:00Z",
                    origin="Alice <alice@apex.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            revision=1,
            body_markdown=f"# Agreement\nRetainer at {fee}.\n",
        )
        prop = Proposal(
            proposal_id=f"prop-init-{card_id}",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial card creation",
        )
        prop.approve_as_routine_ai(
            agent_name="ai_secretary_history_test",
            statement="Routine initial card creation",
        )
        self.authority.execute_transaction(prop, actor="ai_secretary_history_test")
        return card

    def _supersede_card(
        self,
        pred_id: str,
        succ_id: str,
        expected_rev: int,
        new_fee: str = "$5,000/month",
    ) -> MemoryCard:
        succ_card = MemoryCard(
            id=succ_id,
            title="Contract Renewal - Apex Retail - Fee Amendment",
            summary=f"Board approved amended retainer at {new_fee} starting Dec 15, 2026.",
            tags=["contract", "renewal", "customer:apex", "rescheduled"],
            status=CardStatus.ACTIVE,
            decision=f"Updated retainer to {new_fee}",
            reason="Fee amendment correspondence",
            source_refs=[
                SourceRef(
                    ref_id="msg-002",
                    source_type="gmail_message",
                    date="2026-11-10T16:00:00Z",
                    origin="Alice <alice@apex.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            revision=expected_rev + 1,
            supersedes=pred_id,
            body_markdown=f"# Amendment\nRetainer updated to {new_fee}.\n",
        )
        prop = Proposal(
            proposal_id=f"prop-sup-{succ_id}",
            action_type="supersede",
            target_card_id=pred_id,
            proposed_card=succ_card,
            expected_revision=expected_rev,
            reason="Amended fee from correspondence",
        )
        prop.approve_as_routine_ai(
            agent_name="ai_secretary_history_test",
            statement=f"Routine supersede of {pred_id} with {succ_id}",
        )
        self.authority.execute_transaction(prop, actor="ai_secretary_history_test")
        return succ_card

    def test_predecessor_archived_with_exact_prior_bytes_on_supersede(self):
        """Predecessor card's exact prior bytes are archived to immutable revision artifact before overwrite."""
        # 1. Create initial card (rev 1)
        initial_card = self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        self.assertIsNotNone(pred_f)
        prior_bytes = self.adapter.get_file_content(pred_f.file_id)
        prior_hash = hashlib.sha256(prior_bytes.encode("utf-8")).hexdigest()

        # 2. Supersede with okf-0002 (rev 2)
        succ_card = self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")

        # 3. Check Drive files
        all_files = self.adapter.list_files(parent_id=self.root_folder.file_id)
        file_names = {f.name: f for f in all_files}

        expected_archive_name = f"history-okf-0001-r1-{prior_hash}.md"
        self.assertIn(expected_archive_name, file_names, "Immutable revision artifact missing from Drive")

        # Verify exact prior bytes in archive
        archive_content = self.adapter.get_file_content(file_names[expected_archive_name].file_id)
        self.assertEqual(archive_content, prior_bytes, "Archive does not match exact pre-correction prior bytes")
        self.assertIn("$4,500/month", archive_content)

        # Predecessor okf-0001.md has been updated to rev 2 (superseded)
        pred_updated = self.adapter.get_file_content(file_names["okf-0001.md"].file_id)
        self.assertIn('"status": "superseded"', pred_updated)
        self.assertIn('"revision": 2', pred_updated)
        self.assertIn('"superseded_by": "okf-0002"', pred_updated)

        # Successor okf-0002.md is rev 2 (active)
        succ_raw = self.adapter.get_file_content(file_names["okf-0002.md"].file_id)
        self.assertIn('"status": "active"', succ_raw)
        self.assertIn('"revision": 2', succ_raw)
        self.assertIn('"supersedes": "okf-0001"', succ_raw)

        # 4. History Read API verification
        hist_pred = self.authority.read_card_history("okf-0001")
        self.assertEqual(hist_pred["card_id"], "okf-0001")
        self.assertEqual(hist_pred["current_status"], "superseded")
        self.assertEqual(hist_pred["current_revision"], 2)
        self.assertEqual(hist_pred["superseded_by"], "okf-0002")
        self.assertTrue(hist_pred["has_hash_matched_archives"])

        revs = {r["revision"]: r for r in hist_pred["revisions"]}
        self.assertIn(1, revs)
        self.assertEqual(revs[1]["archive_status"], "HASH_MATCHED_ARCHIVE")
        self.assertTrue(revs[1]["is_hash_verified"])
        self.assertEqual(revs[1]["sha256"], prior_hash)
        self.assertEqual(revs[1]["exact_content"], prior_bytes)
        self.assertIn("$4,500/month", revs[1]["decision"])

        self.assertIn(2, revs)
        self.assertEqual(revs[2]["archive_status"], "CURRENT_HEAD")
        self.assertEqual(revs[2]["status"], "superseded")

        # Successor history read API
        hist_succ = self.authority.read_card_history("okf-0002")
        self.assertEqual(hist_succ["card_id"], "okf-0002")
        self.assertEqual(hist_succ["current_status"], "active")
        self.assertEqual(hist_succ["supersedes"], "okf-0001")
        self.assertEqual(hist_succ["correction_links"]["supersedes_chain"], ["okf-0001"])

    def test_multiple_corrections_chain_preserved(self):
        """Full correction chain across multiple updates (A -> B -> C) preserves exact prior bytes for each step."""
        # Step 1: okf-0001 (rev 1, $4,000)
        self._create_initial_card("okf-0001", fee="$4,000/month")
        raw_001 = self.adapter.get_file_content(
            self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md").file_id
        )
        hash_001 = hashlib.sha256(raw_001.encode("utf-8")).hexdigest()

        # Step 2: okf-0002 supersedes okf-0001 (rev 2, $4,500)
        self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$4,500/month")
        raw_002 = self.adapter.get_file_content(
            self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0002.md").file_id
        )
        hash_002 = hashlib.sha256(raw_002.encode("utf-8")).hexdigest()

        # Step 3: okf-0003 supersedes okf-0002 (rev 3, $5,000)
        self._supersede_card("okf-0002", "okf-0003", expected_rev=2, new_fee="$5,000/month")

        # Verify archives on Drive
        all_files = {f.name: f for f in self.adapter.list_files(parent_id=self.root_folder.file_id)}
        arch_001_name = f"history-okf-0001-r1-{hash_001}.md"
        arch_002_name = f"history-okf-0002-r2-{hash_002}.md"

        self.assertIn(arch_001_name, all_files)
        self.assertIn(arch_002_name, all_files)

        # Check content
        self.assertEqual(self.adapter.get_file_content(all_files[arch_001_name].file_id), raw_001)
        self.assertEqual(self.adapter.get_file_content(all_files[arch_002_name].file_id), raw_002)

        # Verify full supersedes chain from okf-0003
        hist_003 = self.authority.read_card_history("okf-0003")
        self.assertEqual(hist_003["correction_links"]["supersedes_chain"], ["okf-0002", "okf-0001"])

        # Verify full superseded_by chain from okf-0001
        hist_001 = self.authority.read_card_history("okf-0001")
        self.assertEqual(hist_001["correction_links"]["superseded_by_chain"], ["okf-0002", "okf-0003"])

    def test_archive_creation_failure_prevents_predecessor_overwrite(self):
        """If archive creation on Drive fails or times out, predecessor is NOT overwritten."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        original_pred_content = self.adapter.get_file_content(pred_f.file_id)

        # Injected failure on creating history archive
        orig_create = self.adapter.create_file

        def failing_create(name, content, parent_id=None, mime_type="text/markdown"):
            if name.startswith("history-"):
                raise IOError("Simulated network timeout during archive creation on Drive")
            return orig_create(name, content, parent_id=parent_id, mime_type=mime_type)

        self.adapter.create_file = failing_create

        with self.assertRaises(IOError) as ctx:
            self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")
        self.assertIn("Simulated network timeout", str(ctx.exception))

        # RESTORE ADAPTER
        self.adapter.create_file = orig_create

        # Verify predecessor file was completely UNTOUCHED
        pred_f_after = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        after_content = self.adapter.get_file_content(pred_f_after.file_id)
        self.assertEqual(after_content, original_pred_content, "Predecessor was mutated despite archive creation failure!")
        self.assertIn('"revision": 1', after_content)
        self.assertIn('"status": "active"', after_content)

        # Verify okf-0002.md was not promoted
        all_drive_names = [f.name for f in self.adapter.list_files(parent_id=self.root_folder.file_id)]
        self.assertNotIn("okf-0002.md", all_drive_names)

    def test_archive_readback_hash_mismatch_prevents_predecessor_overwrite(self):
        """If newly created archive readback fails hash verification, predecessor is NOT overwritten."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        original_pred_content = self.adapter.get_file_content(pred_f.file_id)

        orig_get_content = self.adapter.get_file_content

        def corrupted_archive_get(file_id):
            # If reading the archive file, return corrupted bytes
            files = self.adapter.list_files(parent_id=self.root_folder.file_id)
            for f in files:
                if f.file_id == file_id and f.name.startswith("history-"):
                    return "Corrupted truncated byte content on Drive"
            return orig_get_content(file_id)

        self.adapter.get_file_content = corrupted_archive_get

        with self.assertRaises(StorageInconsistentError) as ctx:
            self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")
        self.assertIn("Predecessor archive readback verification failed", str(ctx.exception))

        self.adapter.get_file_content = orig_get_content

        # Verify predecessor was NOT overwritten
        pred_after = self.adapter.get_file_content(pred_f.file_id)
        self.assertEqual(pred_after, original_pred_content)

    def test_existing_matching_archive_on_retry_not_silently_overwritten(self):
        """In retry scenario where archive was already created, existing file is verified without calling update_file."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        raw_pred = self.adapter.get_file_content(pred_f.file_id)
        pred_hash = hashlib.sha256(raw_pred.encode("utf-8")).hexdigest()

        # Pre-create the exact archive on Drive (simulating retry after crash)
        archive_name = f"history-okf-0001-r1-{pred_hash}.md"
        arch_f = self.adapter.create_file(archive_name, raw_pred, parent_id=self.root_folder.file_id)

        # Spy on update_file to ensure archive is NEVER overwritten
        orig_update = self.adapter.update_file
        updated_file_ids = []

        def tracked_update(file_id, content):
            updated_file_ids.append(file_id)
            return orig_update(file_id, content)

        self.adapter.update_file = tracked_update

        # Run supersede transaction
        succ = self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")
        self.assertIsNotNone(succ)

        # Verify archive file was NOT overwritten
        self.assertNotIn(arch_f.file_id, updated_file_ids, "Existing archive was mutated/overwritten via update_file!")

        # Verify readback works
        hist = self.authority.read_card_history("okf-0001")
        self.assertEqual(hist["revisions"][0]["archive_status"], "HASH_MATCHED_ARCHIVE")

    def test_conflicting_archive_content_fails_closed_rejects_silent_overwrite(self):
        """If an archive file exists on Drive with DIFFERENT content, transaction fails closed and rejects silent overwrite."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        raw_pred = self.adapter.get_file_content(pred_f.file_id)
        pred_hash = hashlib.sha256(raw_pred.encode("utf-8")).hexdigest()

        # Pre-create an archive with conflicting content
        archive_name = f"history-okf-0001-r1-{pred_hash}.md"
        self.adapter.create_file(archive_name, "Conflicting unauthorized content", parent_id=self.root_folder.file_id)

        with self.assertRaises(StorageInconsistentError) as ctx:
            self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")
        self.assertTrue(
            "Archive conflict on Drive" in str(ctx.exception)
            or "Conflicting history archive" in str(ctx.exception)
            or "Unauthorized external card file" in str(ctx.exception)
        )

        # Predecessor was NOT overwritten
        pred_after = self.adapter.get_file_content(pred_f.file_id)
        self.assertEqual(pred_after, raw_pred)

    def test_duplicate_archives_on_drive_fails_closed(self):
        """Duplicate archive files on Drive trigger immediate fail-closed error."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        pred_f = self.authority.resolve_drive_file(self.root_folder.file_id, "okf-0001.md")
        raw_pred = self.adapter.get_file_content(pred_f.file_id)
        pred_hash = hashlib.sha256(raw_pred.encode("utf-8")).hexdigest()

        archive_name = f"history-okf-0001-r1-{pred_hash}.md"
        # Create two files with the exact same name
        self.adapter.create_file(archive_name, raw_pred, parent_id=self.root_folder.file_id)
        self.adapter.create_file(archive_name, raw_pred, parent_id=self.root_folder.file_id)

        with self.assertRaises(StorageInconsistentError) as ctx:
            self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")
        self.assertTrue(
            "Duplicate archive files detected on Drive" in str(ctx.exception)
            or "Duplicate history archive files detected" in str(ctx.exception)
            or "Unauthorized external card file" in str(ctx.exception)
        )

    def test_tampered_history_detected_by_external_edits(self):
        """If an indexed archive file is modified out-of-band on Drive, detect_external_edits raises ExternalEditDetectedError."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")

        all_files = {f.name: f for f in self.adapter.list_files(parent_id=self.root_folder.file_id)}
        arch_file = [f for f in all_files.values() if f.name.startswith("history-okf-0001-")][0]

        # Tamper with archive content
        self.adapter.update_file(arch_file.file_id, "TAMPERED OUT-OF-BAND CONTENT")

        # detect_external_edits must catch it and fail closed
        with self.assertRaises(ExternalEditDetectedError) as ctx:
            self.authority.detect_external_edits(self.root_folder.file_id)
        self.assertIn("External modification detected on history archive", str(ctx.exception))

    def test_missing_archive_reports_explicit_unavailable_never_fabricates(self):
        """When an older revision is in event log but no archive file exists on Drive, status is UNAVAILABLE and no content is fabricated."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")

        # Delete the history archive file from Drive
        all_files = self.adapter.list_files(parent_id=self.root_folder.file_id)
        arch_file = [f for f in all_files if f.name.startswith("history-okf-0001-")][0]
        self.adapter.delete_file(arch_file.file_id)

        # Advance snapshot without history_revisions to simulate legacy or unarchived store
        active_snap = self.authority.get_active_snapshot()
        df = dict(active_snap["drive_files"])
        df.pop(arch_file.file_id, None)
        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=df,
            event_logs=active_snap["event_logs"],
            parent_digest=active_snap["digest"],
            history_revisions={},
        )

        hist = self.authority.read_card_history("okf-0001")
        rev1 = [r for r in hist["revisions"] if r["revision"] == 1][0]

        self.assertEqual(rev1["archive_status"], "UNAVAILABLE")
        self.assertIsNone(rev1["exact_content"])
        self.assertFalse(rev1["is_hash_verified"])
        self.assertIn("unavailable on Google Drive", rev1["reason"])

    def test_corrupted_archive_reports_explicit_corrupt_state(self):
        """When an archive file exists but its content hash does not match expected hash, status is CORRUPTED."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")

        # Corrupt archive file on Drive
        all_files = self.adapter.list_files(parent_id=self.root_folder.file_id)
        arch_file = [f for f in all_files if f.name.startswith("history-okf-0001-")][0]
        self.adapter.update_file(arch_file.file_id, "# Header\nAltered corrupt body text\n")

        # Reconstructor inspects Drive directly and surfaces CORRUPTED / anomalies
        reconstructor = DriveMemoryReconstructor(adapter=self.adapter, folder_id=self.root_folder.file_id)
        view = reconstructor.reconstruct()
        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("Hash divergence on history file" in a for a in view.anomalies_and_uncertainties))

    def test_secretary_and_reconstructor_integration(self):
        """AISecretary and DriveMemoryReconstructor both expose traceable history and exact prior bytes."""
        self._create_initial_card("okf-0001", fee="$4,500/month")
        self._supersede_card("okf-0001", "okf-0002", expected_rev=1, new_fee="$5,000/month")

        # Secretary get_card_history API
        sec_hist = self.secretary.get_card_history("okf-0001")
        self.assertEqual(sec_hist["card_id"], "okf-0001")
        self.assertEqual(sec_hist["current_status"], "superseded")
        self.assertEqual(sec_hist["revisions"][0]["archive_status"], "HASH_MATCHED_ARCHIVE")
        self.assertIn("$4,500/month", sec_hist["revisions"][0]["decision"])

        # DriveMemoryReconstructor in read-only mode without local state
        reconstructor = DriveMemoryReconstructor(adapter=self.adapter, folder_id=self.root_folder.file_id)
        recon_view = reconstructor.reconstruct()
        self.assertEqual(recon_view.status, "INFERRED_READ_ONLY")
        self.assertIn("okf-0001", recon_view.all_cards)

        card_info = recon_view.all_cards["okf-0001"]
        self.assertIn(1, card_info.history_revisions)
        self.assertEqual(card_info.history_revisions[1]["decision"], "Approved retainer at $4,500/month")
        self.assertTrue(card_info.history_revisions[1]["is_hash_verified"])

        # Reconstructor get_card_history API
        rec_hist = reconstructor.get_card_history("okf-0001")
        self.assertEqual(rec_hist["card_id"], "okf-0001")
        self.assertEqual(rec_hist["revisions"][0]["archive_status"], "HASH_MATCHED_ARCHIVE")
        self.assertIn("$4,500/month", rec_hist["revisions"][0]["decision"])


if __name__ == "__main__":
    unittest.main()
