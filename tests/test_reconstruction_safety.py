"""Offline tests for safe read-only memory reconstruction and anomaly detection from Drive.

Verifies:
1. Standard SingleMacDriveAuthority fails closed (ExternalEditDetectedError) when started with empty local state.
2. DriveMemoryReconstructor successfully reconstructs read-only memory from complete Drive files.
3. Zero mutations are performed on Drive (verified via spying adapter).
4. No snapshot auto-promotion occurs in local directory.
5. Missing audit trails (events / commit markers) detected and flagged as PARTIAL_OR_INCONSISTENT.
6. Conflicting duplicate card files detected and flagged as CORRUPTED_OR_AMBIGUOUS.
7. Uncommitted partial staged files detected and categorized as partial transaction artifacts.
8. Hash divergence between card content and event log detected and flagged.
9. Broken supersession links detected.
10. Strict invariant: is_safe_for_writes is ALWAYS False.
"""

import os
import json
import uuid
import hashlib
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    ExternalEditDetectedError,
)
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.reconstruction import DriveMemoryReconstructor
from okf_memory.live_trial import PARENT_DEDICATED_FOLDER_ID


class SpyingMockAdapter(MockDriveAdapter):
    """Spying mock adapter to assert strict non-mutation invariants."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mutating_calls = []

    def create_file(self, *args, **kwargs):
        self.mutating_calls.append(("create_file", args, kwargs))
        return super().create_file(*args, **kwargs)

    def update_file(self, *args, **kwargs):
        self.mutating_calls.append(("update_file", args, kwargs))
        return super().update_file(*args, **kwargs)

    def delete_file(self, *args, **kwargs):
        self.mutating_calls.append(("delete_file", args, kwargs))
        return super().delete_file(*args, **kwargs)

    def create_subfolder(self, *args, **kwargs):
        self.mutating_calls.append(("create_subfolder", args, kwargs))
        return super().create_subfolder(*args, **kwargs)


class TestDriveReconstructionSafety(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_state_dir = Path(self.temp_dir.name)
        self.target_folder_id = "test-sec-folder-123"
        self.adapter = SpyingMockAdapter(
            account_identity="mock-sec@example.test",
            dedicated_folder_id=self.target_folder_id,
        )
        self.adapter.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-p",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }
        self.adapter.folders[self.target_folder_id] = {
            "name": "fictional-trial-sec-test01",
            "etag": "etag-sub",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": PARENT_DEDICATED_FOLDER_ID,
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def _populate_complete_trial_files(self):
        """Helper to populate realistic complete trial files on mock adapter."""
        # 1. okf-0001 (superseded)
        card1 = MemoryCard(
            id="okf-0001",
            title="Contract Renewal Agreement - Apex Retail",
            summary="Apex Retail approves renewal at $4,500/month",
            tags=["contract", "customer:apex", "secretary"],
            status=CardStatus.SUPERSEDED,
            decision="approves renewal at $4,500/month",
            reason="contract renewal",
            source_refs=[
                SourceRef(
                    ref_id="msg-001",
                    source_type="gmail_message",
                    origin="alice@apex-retail.test",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            revision=2,
            supersedes=None,
            superseded_by="okf-0002",
            body_markdown="Agreement details",
        )
        rendered1 = card1.render_markdown()
        hash1 = hashlib.sha256(rendered1.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0001.md", rendered1, parent_id=self.target_folder_id, mime_type="text/markdown")

        # 1b. okf-0001 history archive for revision 1
        card1_r1 = MemoryCard(
            id="okf-0001",
            title="Contract Renewal Agreement - Apex Retail",
            summary="Apex Retail approves renewal at $4,500/month",
            tags=["contract", "customer:apex", "secretary"],
            status=CardStatus.ACTIVE,
            decision="approves renewal at $4,500/month",
            reason="contract renewal",
            source_refs=card1.source_refs,
            revision=1,
            supersedes=None,
            superseded_by=None,
            body_markdown="Agreement details",
        )
        rendered1_r1 = card1_r1.render_markdown()
        hash1_r1 = hashlib.sha256(rendered1_r1.encode("utf-8")).hexdigest()
        self.adapter.create_file(
            f"history-okf-0001-r1-{hash1_r1}.md",
            rendered1_r1,
            parent_id=self.target_folder_id,
            mime_type="text/markdown",
        )

        # 2. okf-0002 (active, supersedes okf-0001)
        card2 = MemoryCard(
            id="okf-0002",
            title="Re: Contract Renewal Agreement - Apex Retail - Revised Fee Addendum",
            summary="Our board approved the revised fee addendum at $5,000/month",
            tags=["contract", "customer:apex", "secretary"],
            status=CardStatus.ACTIVE,
            decision="approved revised fee addendum at $5,000/month",
            reason="revised fee addendum",
            source_refs=[
                SourceRef(
                    ref_id="msg-002",
                    source_type="gmail_message",
                    origin="alice@apex-retail.test",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            revision=2,
            supersedes="okf-0001",
            superseded_by=None,
            body_markdown="Revised fee details",
        )
        rendered2 = card2.render_markdown()
        hash2 = hashlib.sha256(rendered2.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0002.md", rendered2, parent_id=self.target_folder_id, mime_type="text/markdown")

        # 3. Events
        ev1 = (
            json.dumps({"card_id": "okf-0001", "tx_id": "tx-0001", "revision": 1, "sha256": hash1_r1, "action": "create"}) + "\n" +
            json.dumps({"card_id": "okf-0001", "tx_id": "tx-0002", "revision": 2, "sha256": hash1, "action": "supersede"}) + "\n"
        )
        self.adapter.create_file("okf-0001-events.jsonl", ev1, parent_id=self.target_folder_id, mime_type="application/jsonl")

        ev2 = json.dumps({"card_id": "okf-0002", "tx_id": "tx-0002", "revision": 2, "sha256": hash2, "action": "supersede"}) + "\n"
        self.adapter.create_file("okf-0002-events.jsonl", ev2, parent_id=self.target_folder_id, mime_type="application/jsonl")

        # 4. Commit receipts
        com1 = json.dumps({"tx_id": "tx-0001", "status": "COMMITTED", "card_id": "okf-0001"})
        self.adapter.create_file("committed-tx-tx-0001.json", com1, parent_id=self.target_folder_id, mime_type="application/json")

        com2 = json.dumps({"tx_id": "tx-0002", "status": "COMMITTED", "card_id": "okf-0002", "predecessor_id": "okf-0001"})
        self.adapter.create_file("committed-tx-tx-0002.json", com2, parent_id=self.target_folder_id, mime_type="application/json")

        self.adapter.mutating_calls.clear()

    def test_standard_authority_fails_closed_on_empty_local_state(self):
        """Verify that standard SingleMacDriveAuthority refuses to read unmapped Drive files without local snapshot."""
        self._populate_complete_trial_files()

        # Point SingleMacDriveAuthority with empty local state directory
        authority = SingleMacDriveAuthority(
            local_state_dir=self.local_state_dir,
            adapter=self.adapter,
            drive_folder_name="fictional-trial-sec-test01",
        )

        # Invariant: active snapshot is None
        self.assertIsNone(authority.get_active_snapshot())

        # Invariant: detect_external_edits raises ExternalEditDetectedError
        with self.assertRaises(ExternalEditDetectedError) as cm:
            authority.detect_external_edits(self.target_folder_id)
        self.assertIn("External unmapped files detected on Drive before authority initialization", str(cm.exception))

        # Invariant: read_card_with_provenance fails
        with self.assertRaises(ExternalEditDetectedError):
            authority.read_card_with_provenance("okf-0002")

    def test_safe_read_only_reconstruction_complete_scenario(self):
        """Verify DriveMemoryReconstructor successfully reconstructs memory view without mutating Drive or local disk."""
        self._populate_complete_trial_files()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Invariant: Status and completeness
        self.assertEqual(view.status, "INFERRED_READ_ONLY")
        self.assertEqual(view.completeness, "NO_ANOMALIES_OBSERVED_COMPLETENESS_UNKNOWN")
        self.assertFalse(view.is_safe_for_writes)
        self.assertEqual(len(view.anomalies_and_uncertainties), 0)

        # Invariant: Cards correctly partitioned
        self.assertEqual(len(view.active_cards), 1)
        self.assertIn("okf-0002", view.active_cards)
        active_c = view.active_cards["okf-0002"]
        self.assertEqual(active_c["status"], "active")
        self.assertEqual(active_c["supersedes"], "okf-0001")
        self.assertTrue(active_c["is_hash_verified"])
        self.assertTrue(active_c["has_commit_marker"])

        self.assertEqual(len(view.superseded_cards), 1)
        self.assertIn("okf-0001", view.superseded_cards)
        pred_c = view.superseded_cards["okf-0001"]
        self.assertEqual(pred_c["status"], "superseded")
        self.assertEqual(pred_c["superseded_by"], "okf-0002")

        # Invariant: Search works and returns direct answer
        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 1)
        self.assertIn("INFERRED READ-ONLY VIEW FROM DRIVE", search_res["direct_answer"])
        self.assertIn("okf-0002", search_res["direct_answer"])
        self.assertIn("Supersedes earlier card 'okf-0001'", search_res["direct_answer"])

        # Invariant: Zero mutating calls on adapter
        self.assertEqual(len(self.adapter.mutating_calls), 0)

        # Invariant: Local directory remained completely empty (zero auto-promotion)
        self.assertEqual(len(list(self.local_state_dir.iterdir())), 0)

    def test_missing_event_log_and_commit_marker_flagged_as_partial(self):
        """Verify that cards missing event logs or commit markers are flagged with explicit anomalies."""
        # Create lone card without event log or commit marker
        card = MemoryCard(
            id="okf-0003",
            title="Lone Card Without Events",
            summary="Summary",
            tags=["lone"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-001", source_type="doc", origin="test.test")],
            revision=1,
            body_markdown="Body",
        )
        self.adapter.create_file("okf-0003.md", card.render_markdown(), parent_id=self.target_folder_id)
        self.adapter.mutating_calls.clear()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertFalse(view.is_safe_for_writes)
        self.assertGreater(len(view.anomalies_and_uncertainties), 0)
        self.assertTrue(any("Missing event log for card 'okf-0003.md'" in a for a in view.anomalies_and_uncertainties))

    def test_conflicting_duplicate_card_files_flagged_as_ambiguous(self):
        """Verify that duplicate files with identical name are detected and flagged as CORRUPTED_OR_AMBIGUOUS."""
        self._populate_complete_trial_files()

        # Add duplicate okf-0002.md file with different ID on Drive
        self.adapter.create_file("okf-0002.md", "duplicate diverged content", parent_id=self.target_folder_id)
        self.adapter.mutating_calls.clear()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertFalse(view.is_safe_for_writes)
        self.assertTrue(any("Duplicate file conflict" in a for a in view.anomalies_and_uncertainties))

    def test_uncommitted_partial_staged_file_detected(self):
        """Verify that leftover uncommitted staged files are identified as partial transaction artifacts."""
        self._populate_complete_trial_files()

        # Add uncommitted staged file from an incomplete transaction tx-9999
        self.adapter.create_file(
            "staged-tx-tx-9999-okf-0003.md",
            "uncommitted card content",
            parent_id=self.target_folder_id,
        )
        self.adapter.mutating_calls.clear()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertIn("staged-tx-tx-9999-okf-0003.md", view.uncommitted_staged_files)
        self.assertTrue(any("Incomplete/partial transaction artifact" in a for a in view.anomalies_and_uncertainties))

    def test_hash_divergence_detected_between_card_and_event(self):
        """Verify that content tampering/divergence between Drive card and event log is flagged."""
        self._populate_complete_trial_files()

        # Overwrite okf-0002.md content directly on Drive so its hash diverges from event log
        f2 = next(f for f in self.adapter.list_files(parent_id=self.target_folder_id) if f.name == "okf-0002.md")
        tampered_card = MemoryCard(
            id="okf-0002",
            title="Tampered Card Title",
            summary="Tampered summary",
            tags=["tampered"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-tampered", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Tampered body",
        )
        self.adapter.files[f2.file_id]["content"] = tampered_card.render_markdown()
        self.adapter.mutating_calls.clear()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("Hash divergence on 'okf-0002.md'" in a for a in view.anomalies_and_uncertainties))

        # Invariant: search() must fail closed with 0 matches and surface refusal reason
        search_res = reconstructor.search("Tampered")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "CORRUPTED_OR_AMBIGUOUS_STATE")
        self.assertIn("SEARCH REFUSED: CORRUPTED OR AMBIGUOUS DRIVE STATE", search_res["direct_answer"])
        self.assertIn("Hash divergence", search_res["direct_answer"])

    def test_broken_supersession_link_detected(self):
        """Verify that dangling or contradictory supersession links are reported as anomalies."""
        # Create card claiming to supersede non-existent okf-9999
        card = MemoryCard(
            id="okf-0005",
            title="Dangling Link Card",
            summary="Summary",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-005", source_type="doc", origin="test.test")],
            revision=2,
            supersedes="okf-9999",  # DOES NOT EXIST!
            body_markdown="Body",
        )
        self.adapter.create_file("okf-0005.md", card.render_markdown(), parent_id=self.target_folder_id)
        ev5 = json.dumps({"card_id": "okf-0005", "tx_id": "tx-0005", "sha256": hashlib.sha256(card.render_markdown().encode("utf-8")).hexdigest()}) + "\n"
        self.adapter.create_file("okf-0005-events.jsonl", ev5, parent_id=self.target_folder_id)
        com5 = json.dumps({"tx_id": "tx-0005", "status": "COMMITTED"})
        self.adapter.create_file("committed-tx-tx-0005.json", com5, parent_id=self.target_folder_id)
        self.adapter.mutating_calls.clear()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertTrue(any("Dangling predecessor link" in a for a in view.anomalies_and_uncertainties))

    def test_missing_intermediate_history_archive_detected(self):
        """Verify that a missing intermediate archive (rev 2 missing on rev 3 card) is flagged as UNAVAILABLE."""
        card = MemoryCard(
            id="okf-0010",
            title="Three Revision Card",
            summary="Summary rev 3",
            tags=["contract"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-010", source_type="doc", origin="test.test")],
            revision=3,
            body_markdown="Revision 3 body",
        )
        rendered = card.render_markdown()
        h_head = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0010.md", rendered, parent_id=self.target_folder_id)

        # Revision 1 archive present
        card_r1 = MemoryCard(
            id="okf-0010",
            title="Three Revision Card",
            summary="Summary rev 1",
            tags=["contract"],
            status=CardStatus.ACTIVE,
            source_refs=card.source_refs,
            revision=1,
            body_markdown="Revision 1 body",
        )
        r1_raw = card_r1.render_markdown()
        r1_hash = hashlib.sha256(r1_raw.encode("utf-8")).hexdigest()
        self.adapter.create_file(f"history-okf-0010-r1-{r1_hash}.md", r1_raw, parent_id=self.target_folder_id)

        ev = (
            json.dumps({"card_id": "okf-0010", "tx_id": "tx-0010-init", "revision": 1, "sha256": r1_hash, "action": "create"}) + "\n" +
            json.dumps({"card_id": "okf-0010", "tx_id": "tx-0010", "revision": 3, "sha256": h_head, "action": "update"}) + "\n"
        )
        self.adapter.create_file("okf-0010-events.jsonl", ev, parent_id=self.target_folder_id)
        com_init = json.dumps({"tx_id": "tx-0010-init", "status": "COMMITTED", "card_id": "okf-0010"})
        self.adapter.create_file("committed-tx-tx-0010-init.json", com_init, parent_id=self.target_folder_id)
        com = json.dumps({"tx_id": "tx-0010", "status": "COMMITTED", "card_id": "okf-0010"})
        self.adapter.create_file("committed-tx-tx-0010.json", com, parent_id=self.target_folder_id)
        # Note: Revision 2 archive is deliberately MISSING!

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertTrue(any(
            "Missing history archive on Drive: card 'okf-0010' is at revision 3" in a
            and "prior revision 2 artifact is absent" in a
            for a in view.anomalies_and_uncertainties
        ))

        hist = reconstructor.get_card_history("okf-0010")
        self.assertEqual(hist["total_revisions"], 3)
        revs = {r["revision"]: r for r in hist["revisions"]}
        self.assertEqual(revs[1]["archive_status"], "HASH_MATCHED_ARCHIVE")
        self.assertTrue(revs[1]["is_hash_verified"])
        self.assertEqual(revs[2]["archive_status"], "UNAVAILABLE")
        self.assertFalse(revs[2].get("is_hash_verified", False))
        self.assertIsNone(revs[2]["exact_content"])
        self.assertIn("unavailable on Google Drive", revs[2]["reason"])
        self.assertEqual(revs[3]["archive_status"], "CURRENT_HEAD")

    def test_truncated_hash_in_history_filename_flagged_as_unverified_prefix(self):
        """Verify that truncated hash prefix in history filename is flagged and unverified."""
        card = MemoryCard(
            id="okf-0020",
            title="Prefix Test Card",
            summary="Summary rev 2",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-020", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Revision 2 body",
        )
        rendered = card.render_markdown()
        self.adapter.create_file("okf-0020.md", rendered, parent_id=self.target_folder_id)
        ev = json.dumps({"card_id": "okf-0020", "tx_id": "tx-0020", "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest()}) + "\n"
        self.adapter.create_file("okf-0020-events.jsonl", ev, parent_id=self.target_folder_id)
        com = json.dumps({"tx_id": "tx-0020", "status": "COMMITTED"})
        self.adapter.create_file("committed-tx-tx-0020.json", com, parent_id=self.target_folder_id)

        # Create history file with 8-character truncated hash
        card_r1 = MemoryCard(
            id="okf-0020",
            title="Prefix Test Card",
            summary="Summary rev 1",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=card.source_refs,
            revision=1,
            body_markdown="Revision 1 body",
        )
        r1_raw = card_r1.render_markdown()
        full_hash = hashlib.sha256(r1_raw.encode("utf-8")).hexdigest()
        short_hash = full_hash[:8]
        self.adapter.create_file(f"history-okf-0020-r1-{short_hash}.md", r1_raw, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("Insecure truncated hash in history filename" in a for a in view.anomalies_and_uncertainties))
        hist = reconstructor.get_card_history("okf-0020")
        revs = {r["revision"]: r for r in hist["revisions"]}
        self.assertEqual(revs[1]["archive_status"], "UNVERIFIED_PREFIX_ONLY")
        self.assertFalse(revs[1]["is_hash_verified"])

    def test_embedded_archive_metadata_mismatches_detected_as_corrupted(self):
        """Verify that embedded card ID or revision mismatch in archive markdown is flagged as CORRUPTED."""
        card = MemoryCard(
            id="okf-0030",
            title="Metadata Mismatch Card",
            summary="Summary rev 2",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-030", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Revision 2 body",
        )
        rendered = card.render_markdown()
        self.adapter.create_file("okf-0030.md", rendered, parent_id=self.target_folder_id)
        ev = json.dumps({"card_id": "okf-0030", "tx_id": "tx-0030", "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest()}) + "\n"
        self.adapter.create_file("okf-0030-events.jsonl", ev, parent_id=self.target_folder_id)
        com = json.dumps({"tx_id": "tx-0030", "status": "COMMITTED"})
        self.adapter.create_file("committed-tx-tx-0030.json", com, parent_id=self.target_folder_id)

        # Create history file where embedded card has mismatched ID okf-9999
        impostor_card = MemoryCard(
            id="okf-9999",  # MISMATCHED ID!
            title="Impostor Card",
            summary="Summary",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=card.source_refs,
            revision=1,
            body_markdown="Impostor body",
        )
        imp_raw = impostor_card.render_markdown()
        imp_hash = hashlib.sha256(imp_raw.encode("utf-8")).hexdigest()
        self.adapter.create_file(f"history-okf-0030-r1-{imp_hash}.md", imp_raw, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("Mismatched archive card ID" in a for a in view.anomalies_and_uncertainties))
        hist = reconstructor.get_card_history("okf-0030")
        revs = {r["revision"]: r for r in hist["revisions"]}
        self.assertEqual(revs[1]["archive_status"], "CORRUPTED")
        self.assertFalse(revs[1]["is_hash_verified"])

    def test_duplicate_and_contradictory_markers_flagged(self):
        """Verify that duplicate commit markers or contradictory commit/abort markers are detected."""
        self._populate_complete_trial_files()

        # Add contradictory abort marker for committed transaction tx-0001
        abort1 = json.dumps({"tx_id": "tx-0001", "status": "ABORTED"})
        self.adapter.create_file("aborted-tx-tx-0001.json", abort1, parent_id=self.target_folder_id)

        # Add duplicate commit marker for tx-0002 (Drive allows identical filenames with different file IDs)
        com2_dup = json.dumps({"tx_id": "tx-0002", "status": "COMMITTED"})
        self.adapter.create_file("committed-tx-tx-0002.json", com2_dup, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("Contradictory transaction state: transaction 'tx-0001'" in a for a in view.anomalies_and_uncertainties))
        self.assertTrue(any("Duplicate file conflict: multiple commit markers (2) for 'tx-0002'" in a for a in view.anomalies_and_uncertainties))

    def test_successor_beginning_at_higher_revision_does_not_invent_or_report_missing_prior_revisions(self):
        """Verify that successor starting at rev 3 derives creation revision from event and does not claim rev 1-2 missing."""
        # Successor created at revision 3
        card = MemoryCard(
            id="okf-0101",
            title="Successor at Rev 3",
            summary="Successor card beginning at revision 3",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-101", source_type="doc", origin="test.test")],
            revision=3,
            supersedes="okf-0100",
            body_markdown="Body rev 3",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0101.md", rendered, parent_id=self.target_folder_id)

        # Verified creation event at revision 3
        ev_line = json.dumps({
            "card_id": "okf-0101",
            "tx_id": "tx-0101",
            "action": "supersede",
            "revision": 3,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0101-events.jsonl", ev_line, parent_id=self.target_folder_id)
        com = json.dumps({"tx_id": "tx-0101", "status": "COMMITTED"})
        self.adapter.create_file("committed-tx-tx-0101.json", com, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Invariant: Must NOT report missing history archive for revisions 1 or 2
        missing_anoms = [a for a in view.anomalies_and_uncertainties if "okf-0101" in a and "Missing history archive" in a]
        self.assertEqual(len(missing_anoms), 0, f"Unexpected missing archive anomalies: {missing_anoms}")

        # Invariant: get_card_history begins at verified creation revision (rev 3)
        hist = reconstructor.get_card_history("okf-0101")
        self.assertEqual(hist["current_revision"], 3)
        self.assertEqual(hist["creation_revision"], 3)
        self.assertTrue(hist["is_creation_verified"])
        self.assertEqual(hist["total_revisions"], 1)
        self.assertEqual(hist["revisions"][0]["revision"], 3)
        self.assertEqual(hist["revisions"][0]["archive_status"], "CURRENT_HEAD")
        # Invariant: Disclaimer must NOT claim active snapshot
        disclaimer = hist["revisions"][0]["disclaimer"]
        self.assertIn("inferred read-only view", disclaimer)
        self.assertNotIn("active snapshot", disclaimer)

    def test_unverified_creation_revision_marks_lower_bound_unknown_and_anchors_to_lowest_observed(self):
        """Verify that when creation revision is unverified, lower bound is marked unknown without inventing rev 1."""
        card = MemoryCard(
            id="okf-0200",
            title="Unverified Creation Card",
            summary="Card without verified creation event",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-200", source_type="doc", origin="test.test")],
            revision=3,
            body_markdown="Body rev 3",
        )
        rendered = card.render_markdown()
        self.adapter.create_file("okf-0200.md", rendered, parent_id=self.target_folder_id)

        # No event log exists -> unverified creation revision
        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Anomaly must explicitly state historical lower bound is unknown
        self.assertTrue(any("historical lower bound is unknown" in a for a in view.anomalies_and_uncertainties))

        hist = reconstructor.get_card_history("okf-0200")
        self.assertFalse(hist["is_creation_verified"])
        self.assertIsNone(hist["creation_revision"])
        self.assertIn("lower_bound_disclaimer", hist)
        self.assertIn("anchored to lowest observed artifact revision 3", hist["lower_bound_disclaimer"])
        self.assertEqual(hist["total_revisions"], 1)
        self.assertEqual(hist["revisions"][0]["revision"], 3)

    def test_dos_protection_rejects_huge_untrusted_revisions(self):
        """Verify that untrusted cards with excessive revision numbers cannot trigger denial of service."""
        card = MemoryCard(
            id="okf-0300",
            title="Untrusted Huge Revision Card",
            summary="Card with revision exceeding safety limit",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-300", source_type="doc", origin="test.test")],
            revision=99_999_999,  # HUGE UNTRUSTED REVISION
            body_markdown="Malicious huge revision body",
        )
        rendered = card.render_markdown()
        self.adapter.create_file("okf-0300.md", rendered, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Invariant: Flagged as anomaly to prevent DOS
        self.assertTrue(any("exceeds safe limit 10000" in a for a in view.anomalies_and_uncertainties))

        # Invariant: get_card_history refuses enumeration without looping
        hist = reconstructor.get_card_history("okf-0300")
        self.assertEqual(len(hist["revisions"]), 0)
        self.assertIn("denial of service", hist["disclaimer"])

    def test_non_creation_fallback_removed_rejects_update_only_event(self):
        """Verify that event log containing only update actions cannot invent creation revision."""
        card = MemoryCard(
            id="okf-0400",
            title="Update Only Card",
            summary="Card with only update events",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-400", source_type="doc", origin="test.test")],
            revision=4,
            body_markdown="Body rev 4",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0400.md", rendered, parent_id=self.target_folder_id)

        # Event has action 'update' (NOT create or supersede)
        ev_line = json.dumps({
            "card_id": "okf-0400",
            "tx_id": "tx-0400",
            "action": "update",
            "revision": 4,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0400-events.jsonl", ev_line, parent_id=self.target_folder_id)
        com = json.dumps({"tx_id": "tx-0400", "status": "COMMITTED", "card_id": "okf-0400"})
        self.adapter.create_file("committed-tx-tx-0400.json", com, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Invariant: Creation revision must NOT be derived from update event
        cinfo = view.all_cards["okf-0400"]
        self.assertFalse(cinfo.is_creation_verified)
        self.assertIsNone(cinfo.creation_revision)
        self.assertTrue(any("creation revision lower bound is unknown" in a for a in view.anomalies_and_uncertainties))

        hist = reconstructor.get_card_history("okf-0400")
        self.assertFalse(hist["is_creation_verified"])
        self.assertIn("lower_bound_disclaimer", hist)
        self.assertIn("lower bound is unknown and anchored to lowest observed artifact revision 4", hist["lower_bound_disclaimer"])

    def test_duplicate_commit_markers_invalidate_creation_linkage(self):
        """Verify that duplicate commit markers prevent establishing verified creation revision."""
        card = MemoryCard(
            id="okf-0500",
            title="Duplicate Marker Card",
            summary="Card with duplicate commit markers",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-500", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Body rev 2",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0500.md", rendered, parent_id=self.target_folder_id)

        ev_line = json.dumps({
            "card_id": "okf-0500",
            "tx_id": "tx-0500",
            "action": "create",
            "revision": 2,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0500-events.jsonl", ev_line, parent_id=self.target_folder_id)

        # Two duplicate commit markers for tx-0500
        com1 = json.dumps({"tx_id": "tx-0500", "status": "COMMITTED", "card_id": "okf-0500"})
        com2 = json.dumps({"tx_id": "tx-0500", "status": "COMMITTED", "card_id": "okf-0500"})
        self.adapter.create_file("committed-tx-tx-0500.json", com1, parent_id=self.target_folder_id)
        self.adapter.create_file("committed-tx-tx-0500.json", com2, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("multiple commit markers (2) for 'tx-0500'" in a for a in view.anomalies_and_uncertainties))
        cinfo = view.all_cards["okf-0500"]
        self.assertFalse(cinfo.is_creation_verified)
        self.assertIsNone(cinfo.creation_revision)

    def test_contradictory_commit_abort_markers_invalidate_creation_linkage(self):
        """Verify that conflicting commit and abort markers prevent establishing verified creation revision."""
        card = MemoryCard(
            id="okf-0600",
            title="Conflicting Marker Card",
            summary="Card with conflicting commit and abort markers",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-600", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Body rev 2",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0600.md", rendered, parent_id=self.target_folder_id)

        ev_line = json.dumps({
            "card_id": "okf-0600",
            "tx_id": "tx-0600",
            "action": "create",
            "revision": 2,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0600-events.jsonl", ev_line, parent_id=self.target_folder_id)

        # Both commit and abort markers exist
        com = json.dumps({"tx_id": "tx-0600", "status": "COMMITTED", "card_id": "okf-0600"})
        abort = json.dumps({"tx_id": "tx-0600", "status": "ABORTED"})
        self.adapter.create_file("committed-tx-tx-0600.json", com, parent_id=self.target_folder_id)
        self.adapter.create_file("aborted-tx-tx-0600.json", abort, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("both commit and abort markers on Drive" in a for a in view.anomalies_and_uncertainties))
        cinfo = view.all_cards["okf-0600"]
        self.assertFalse(cinfo.is_creation_verified)
        self.assertIsNone(cinfo.creation_revision)

    def test_commit_marker_content_mismatched_card_id_rejected(self):
        """Verify that commit marker content with mismatched card_id fails linkage."""
        card = MemoryCard(
            id="okf-0700",
            title="Mismatched Marker Card",
            summary="Card with mismatched commit marker content",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-700", source_type="doc", origin="test.test")],
            revision=1,
            body_markdown="Body rev 1",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0700.md", rendered, parent_id=self.target_folder_id)

        ev_line = json.dumps({
            "card_id": "okf-0700",
            "tx_id": "tx-0700",
            "action": "create",
            "revision": 1,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0700-events.jsonl", ev_line, parent_id=self.target_folder_id)

        # Commit marker content claims card_id is okf-IMPOSTOR
        com = json.dumps({"tx_id": "tx-0700", "status": "COMMITTED", "card_id": "okf-IMPOSTOR"})
        self.adapter.create_file("committed-tx-tx-0700.json", com, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("mismatches event card_id 'okf-0700'" in a for a in view.anomalies_and_uncertainties))
        cinfo = view.all_cards["okf-0700"]
        self.assertFalse(cinfo.is_creation_verified)
        self.assertIsNone(cinfo.creation_revision)

    def test_commit_marker_invalid_status_rejected(self):
        """Verify that commit marker content with non-COMMITTED status fails linkage."""
        card = MemoryCard(
            id="okf-0800",
            title="Invalid Status Marker Card",
            summary="Card with invalid commit marker status",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-800", source_type="doc", origin="test.test")],
            revision=1,
            body_markdown="Body rev 1",
        )
        rendered = card.render_markdown()
        h_card = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        self.adapter.create_file("okf-0800.md", rendered, parent_id=self.target_folder_id)

        ev_line = json.dumps({
            "card_id": "okf-0800",
            "tx_id": "tx-0800",
            "action": "create",
            "revision": 1,
            "sha256": h_card,
        }) + "\n"
        self.adapter.create_file("okf-0800-events.jsonl", ev_line, parent_id=self.target_folder_id)

        # Commit marker has status 'FAILED' instead of 'COMMITTED'
        com = json.dumps({"tx_id": "tx-0800", "status": "FAILED", "card_id": "okf-0800"})
        self.adapter.create_file("committed-tx-tx-0800.json", com, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertTrue(any("Invalid commit marker status 'FAILED'" in a for a in view.anomalies_and_uncertainties))
        cinfo = view.all_cards["okf-0800"]
        self.assertFalse(cinfo.is_creation_verified)
        self.assertIsNone(cinfo.creation_revision)

    def test_search_fails_closed_on_duplicate_card_files(self):
        """Verify that search() refuses to return arbitrary active card when duplicate card files exist."""
        self._populate_complete_trial_files()

        # Create a second file with the exact same name okf-0002.md on Drive but different content
        card_dup = MemoryCard(
            id="okf-0002",
            title="Duplicate Conflicting Card",
            summary="Conflicting summary claiming $10,000/month",
            tags=["contract"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-dup", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Conflicting duplicate body",
        )
        self.adapter.create_file("okf-0002.md", card_dup.render_markdown(), parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("files named 'okf-0002.md' exist on Drive" in a for a in view.anomalies_and_uncertainties))

        # Invariant: search() refuses active answers, does NOT arbitrarily return the first card
        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "CORRUPTED_OR_AMBIGUOUS_STATE")
        self.assertIn("SEARCH REFUSED: CORRUPTED OR AMBIGUOUS DRIVE STATE", search_res["direct_answer"])
        self.assertIn("duplicate files", search_res["direct_answer"].lower())

    def test_search_fails_closed_on_duplicate_event_logs(self):
        """Verify that search() refuses to serve active answers when duplicate event logs exist."""
        self._populate_complete_trial_files()

        # Create duplicate event log on Drive
        self.adapter.create_file(
            "okf-0002-events.jsonl",
            json.dumps({"card_id": "okf-0002", "tx_id": "tx-dup"}) + "\n",
            parent_id=self.target_folder_id,
        )

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("multiple event logs (2) for 'okf-0002'" in a for a in view.anomalies_and_uncertainties))

        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "CORRUPTED_OR_AMBIGUOUS_STATE")
        self.assertIn("SEARCH REFUSED", search_res["direct_answer"])

    def test_search_fails_closed_on_duplicate_commit_markers(self):
        """Verify that search() refuses to serve active answers when duplicate commit markers exist."""
        self._populate_complete_trial_files()

        # Add duplicate commit marker on Drive
        com_dup = json.dumps({"tx_id": "tx-0002", "status": "COMMITTED", "card_id": "okf-0002"})
        self.adapter.create_file("committed-tx-tx-0002.json", com_dup, parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "CORRUPTED_OR_AMBIGUOUS_STATE")
        self.assertIn("SEARCH REFUSED", search_res["direct_answer"])

    def test_search_fails_closed_on_hash_divergence(self):
        """Verify that search() refuses to serve active answers when card content diverges from event log hash."""
        self._populate_complete_trial_files()

        # Modify card content on Drive without updating event log
        card_f = next(f for f in self.adapter.list_files(parent_id=self.target_folder_id) if f.name == "okf-0002.md")
        divergent_card = MemoryCard(
            id="okf-0002",
            title="Divergent Title",
            summary="Divergent summary",
            tags=["contract"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="src-div", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Divergent body content",
        )
        self.adapter.files[card_f.file_id]["content"] = divergent_card.render_markdown()

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "CORRUPTED_OR_AMBIGUOUS")
        self.assertTrue(any("Hash divergence on 'okf-0002.md'" in a for a in view.anomalies_and_uncertainties))

        search_res = reconstructor.search("Divergent")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "CORRUPTED_OR_AMBIGUOUS_STATE")
        self.assertIn("SEARCH REFUSED: CORRUPTED OR AMBIGUOUS DRIVE STATE", search_res["direct_answer"])
        self.assertIn("content hash divergence", search_res["direct_answer"])

    def test_search_fails_closed_on_uncommitted_staged_card(self):
        """Verify search() refuses active answers when uncommitted staged transactions exist (PARTIAL_OR_INCONSISTENT)."""
        self._populate_complete_trial_files()

        # Add uncommitted staged file on Drive
        self.adapter.create_file(
            "staged-tx-partial-okf-9999.md",
            "# Staged uncommitted card\nBody content",
            parent_id=self.target_folder_id,
        )

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertIn("staged-tx-partial-okf-9999.md", view.uncommitted_staged_files)

        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "PARTIAL_OR_INCONSISTENT_STATE")
        self.assertIn("SEARCH REFUSED: PARTIAL OR INCONSISTENT DRIVE STATE", search_res["direct_answer"])
        self.assertIn("uncommitted staged files", search_res["direct_answer"])

    def test_search_fails_closed_on_missing_latest_commit_marker(self):
        """Verify search() refuses active answers when commit marker for latest transaction is missing."""
        self._populate_complete_trial_files()

        # Remove commit marker for tx-0002
        com2_file = next(f for f in self.adapter.list_files(parent_id=self.target_folder_id) if f.name == "committed-tx-tx-0002.json")
        self.adapter.delete_file(com2_file.file_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        self.assertEqual(view.completeness, "PARTIAL_OR_INCONSISTENT")
        self.assertTrue(any("Missing valid, unique, non-conflicting commit marker for transaction 'tx-0002'" in a for a in view.anomalies_and_uncertainties))

        search_res = reconstructor.search("Apex Retail")
        self.assertEqual(search_res["total_matches"], 0)
        self.assertEqual(len(search_res["matches"]), 0)
        self.assertEqual(search_res["refusal_reason"], "PARTIAL_OR_INCONSISTENT_STATE")
        self.assertIn("SEARCH REFUSED: PARTIAL OR INCONSISTENT DRIVE STATE", search_res["direct_answer"])
        self.assertIn("missing event logs or commit markers", search_res["direct_answer"])

    def test_pending_resolution_and_resolved_cards_not_mislabeled_as_superseded(self):
        """Verify non-active cards with pending_resolution or resolved status are partitioned cleanly and not reported as superseded."""
        card_pending = MemoryCard(
            id="okf-pending",
            title="Pending Resolution Card",
            summary="Card pending resolution",
            tags=["pending"],
            status=CardStatus.PENDING_RESOLUTION,
            source_refs=[SourceRef(ref_id="src-p", source_type="doc", origin="test.test")],
            revision=1,
            body_markdown="Pending body",
        )
        self.adapter.create_file("okf-pending.md", card_pending.render_markdown(), parent_id=self.target_folder_id)

        card_resolved = MemoryCard(
            id="okf-resolved",
            title="Resolved Card",
            summary="Card resolved successfully",
            tags=["resolved"],
            status=CardStatus.RESOLVED,
            source_refs=[SourceRef(ref_id="src-r", source_type="doc", origin="test.test")],
            revision=2,
            body_markdown="Resolved body",
        )
        self.adapter.create_file("okf-resolved.md", card_resolved.render_markdown(), parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        view = reconstructor.reconstruct()

        # Invariant: Neither card is mislabeled as superseded or active
        self.assertNotIn("okf-pending", view.superseded_cards)
        self.assertNotIn("okf-resolved", view.superseded_cards)
        self.assertNotIn("okf-pending", view.active_cards)
        self.assertNotIn("okf-resolved", view.active_cards)

        # Invariant: Each appears in its distinct status collection and in non_active_cards
        self.assertIn("okf-pending", view.pending_resolution_cards)
        self.assertIn("okf-resolved", view.resolved_cards)
        self.assertIn("okf-pending", view.non_active_cards)
        self.assertIn("okf-resolved", view.non_active_cards)

        # Check serialized dictionary counts and collections
        view_dict = view.to_dict()
        self.assertEqual(view_dict["total_superseded_cards"], 0)
        self.assertEqual(view_dict["total_pending_resolution_cards"], 1)
        self.assertEqual(view_dict["total_resolved_cards"], 1)
        self.assertEqual(view_dict["total_non_active_cards"], 2)
        self.assertEqual(view_dict["total_active_cards"], 0)

    def test_get_card_history_does_not_present_duplicate_or_hash_mismatched_as_trustworthy(self):
        """Verify get_card_history marks duplicate or hash-mismatched cards as untrustworthy and suppresses content."""
        # 1. Duplicate card files case
        card_dup1 = MemoryCard(
            id="okf-dup",
            title="Card A",
            summary="Summary A",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="s1", source_type="doc", origin="t.t")],
            revision=1,
            body_markdown="Body A",
        )
        self.adapter.create_file("okf-dup.md", card_dup1.render_markdown(), parent_id=self.target_folder_id)
        self.adapter.create_file("okf-dup.md", card_dup1.render_markdown() + "\nExtra duplicate", parent_id=self.target_folder_id)

        reconstructor = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        hist_dup = reconstructor.get_card_history("okf-dup")

        self.assertFalse(hist_dup["is_trustworthy"])
        self.assertEqual(hist_dup["trust_status"], "CONFLICT_OR_DUPLICATE")
        head_rev_dup = next(r for r in hist_dup["revisions"] if r["revision"] == 1)
        self.assertEqual(head_rev_dup["archive_status"], "CONFLICT_OR_DUPLICATE")
        self.assertFalse(head_rev_dup["is_hash_verified"])
        self.assertIsNone(head_rev_dup["exact_content"])
        self.assertIn("Multiple conflicting files", head_rev_dup["reason"])

        # 2. Hash mismatch case
        card_tampered = MemoryCard(
            id="okf-tampered",
            title="Card Tampered",
            summary="Summary Tampered",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[SourceRef(ref_id="s2", source_type="doc", origin="t.t")],
            revision=1,
            body_markdown="Tampered Body on Drive",
        )
        self.adapter.create_file("okf-tampered.md", card_tampered.render_markdown(), parent_id=self.target_folder_id)
        # Event log records different hash
        ev = json.dumps({
            "card_id": "okf-tampered",
            "tx_id": "tx-tamp",
            "action": "create",
            "revision": 1,
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
        }) + "\n"
        self.adapter.create_file("okf-tampered-events.jsonl", ev, parent_id=self.target_folder_id)

        reconstructor2 = DriveMemoryReconstructor(self.adapter, folder_id=self.target_folder_id)
        hist_tamp = reconstructor2.get_card_history("okf-tampered")

        self.assertFalse(hist_tamp["is_trustworthy"])
        self.assertEqual(hist_tamp["trust_status"], "CORRUPTED_OR_AMBIGUOUS")
        head_rev_tamp = next(r for r in hist_tamp["revisions"] if r["revision"] == 1)
        self.assertEqual(head_rev_tamp["archive_status"], "CORRUPTED")
        self.assertFalse(head_rev_tamp["is_hash_verified"])
        self.assertIsNone(head_rev_tamp["exact_content"])
        self.assertIn("Card content SHA-256 diverges from event log hash", head_rev_tamp["reason"])


if __name__ == "__main__":
    unittest.main()
