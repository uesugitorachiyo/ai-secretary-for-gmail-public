"""Tests for safe fail-closed stub behavior of manual_recover_interrupted_promotion in OKF Memory.

Verifies:
1. Manual recovery from interrupted canonical promotion is UNIMPLEMENTED and unconditionally FAILS CLOSED.
2. ZERO mutating adapter calls (create, update, delete, folder create) are made under ANY conditions.
3. Tests confirm zero mutating adapter calls even when journal and external Drive files are ADVERSARIAL:
   - S1/S2: Duplicate event logs or retry attempts.
   - S3/S4: Out-of-band external edits or forged event prefixes.
   - S5: Crash between canonical write and journal update (promoted_files empty).
   - S6: Journal listing canonical file as promoted without a pre-image.
   - S7: Pre-image content in journal corrupt or mismatching parent snapshot.
   - S8: Parent sequence or digest mismatch between journal and active snapshot.
4. Active journal and staged files are strictly preserved intact on disk for forensic inspection.
5. In-process override switch is completely prohibited (no allow_unverified_mutation parameter).
6. Fail-closed validations on corrupted journal, missing journal, or invalid actions.
"""

import unittest
import tempfile
import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    Proposal,
    StorageInconsistentError,
)
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.authority import SingleMacDriveAuthority


class SpyingDriveAdapter(MockDriveAdapter):
    """Mock adapter that records all mutating calls to verify strict non-mutation invariants."""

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

    def create_folder(self, *args, **kwargs):
        self.mutating_calls.append(("create_folder", args, kwargs))
        return super().create_folder(*args, **kwargs)

    def reset_mutating_calls(self):
        self.mutating_calls.clear()


class TestManualRecovery(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_state_dir = Path(self.temp_dir.name) / "local_authority_state"
        self.local_state_dir.mkdir(parents=True, exist_ok=True)
        self.folder_name = "test-recovery-folder"

        # Baseline: commit card okf-0001 at Sequence 1 using exact concrete MockDriveAdapter
        mock_adapter = MockDriveAdapter(dedicated_folder_id="mock-root-1")
        self.root_folder = mock_adapter.get_or_create_root_folder(self.folder_name)
        mock_adapter.dedicated_folder_id = self.root_folder.file_id

        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.local_state_dir,
            adapter=mock_adapter,
            drive_folder_name=self.folder_name,
        )

        card1 = MemoryCard(
            id="okf-0001",
            title="Baseline Deliverables Milestone",
            summary="Deliverables due Friday 2026-11-13 at 17:00 UTC.",
            tags=["milestone", "deadline"],
            status=CardStatus.ACTIVE,
            decision="Baseline Friday milestone.",
            reason="Kickoff baseline.",
            source_refs=[
                SourceRef(
                    ref_id="src-lead-01",
                    source_type="fictional_note",
                    date="2026-11-10",
                    origin="engineering-lead",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Note: Friday baseline",
                )
            ],
            created_at="2026-11-10T10:00:00Z",
            updated_at="2026-11-10T10:00:00Z",
            revision=1,
        )
        prop1 = Proposal(
            proposal_id="prop-base-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Baseline creation",
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)
        self.authority.execute_transaction(prop1, actor="antigravity")

        snap1 = self.authority.get_active_snapshot()
        self.assertEqual(snap1["sequence"], 1)
        self.assertIn("okf-0001", snap1["cards"])

        # Switch to SpyingDriveAdapter to record mutating calls during recovery tests
        self.adapter = SpyingDriveAdapter(dedicated_folder_id=self.root_folder.file_id)
        self.adapter.files = mock_adapter.files
        self.authority.adapter = self.adapter
        self.adapter.reset_mutating_calls()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_manual_recovery_unconditionally_fails_closed_zero_adapter_mutations(self):
        """Both rollback and rollforward unconditionally raise StorageInconsistentError with ZERO adapter mutations."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50009"

        card_content = "# okf-0002"
        f_promoted = self.adapter.create_file("okf-0002.md", card_content, parent_id=root_id)
        self.adapter.reset_mutating_calls()

        files_before = {f.file_id: f.name for f in self.adapter.list_files(parent_id=root_id)}

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": None,
            "expected_files": {f"staged-{tx_id}-okf-0002.md": "fakehash"},
            "pre_images": {},
            "promoted_files": ["okf-0002.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        # Rollback must fail closed unconditionally
        with self.assertRaises(StorageInconsistentError) as ctx_rb:
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")
        self.assertIn("recovery is UNIMPLEMENTED", str(ctx_rb.exception))
        self.assertIn("Zero mutations or deletions were performed", str(ctx_rb.exception))
        self.assertEqual(self.adapter.mutating_calls, [], "Rollback must make zero mutating adapter calls")

        # Rollforward must fail closed unconditionally
        with self.assertRaises(StorageInconsistentError) as ctx_rf:
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollforward")
        self.assertIn("recovery is UNIMPLEMENTED", str(ctx_rf.exception))
        self.assertIn("Zero mutations or deletions were performed", str(ctx_rf.exception))
        self.assertEqual(self.adapter.mutating_calls, [], "Rollforward must make zero mutating adapter calls")

        # Drive files must remain completely unchanged
        files_after = {f.file_id: f.name for f in self.adapter.list_files(parent_id=root_id)}
        self.assertEqual(files_before, files_after)
        self.assertIn(f_promoted.file_id, files_after)

        # Journal file must remain preserved on disk for forensic inspection
        self.assertTrue(self.authority.journal_file.is_file())

    def test_adversarial_corrupted_preimages_no_mutating_calls(self):
        """Even with adversarial/corrupted pre-images in journal, zero mutating adapter calls occur."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50007"

        # Journal with adversarial corrupted pre-image
        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": "okf-0001",
            "expected_files": {f"staged-{tx_id}-okf-0002.md": "fakehash"},
            "pre_images": {
                "okf-0001.md": {
                    "file_id": self.authority.get_active_snapshot()["cards"]["okf-0001"]["file_id"],
                    "content": "MALICIOUS CORRUPTED PRE-IMAGE CONTENT",
                }
            },
            "promoted_files": ["okf-0002.md", "okf-0001.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        pred_fid = self.authority.get_active_snapshot()["cards"]["okf-0001"]["file_id"]
        orig_pred_content = self.adapter.get_file_content(pred_fid)

        self.adapter.reset_mutating_calls()

        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")

        self.assertEqual(self.adapter.mutating_calls, [], "Zero mutating adapter calls despite corrupt preimage")

        # Predecessor content on Drive remains completely untouched
        self.assertEqual(self.adapter.get_file_content(pred_fid), orig_pred_content)

    def test_adversarial_forged_events_and_external_edits_no_mutating_calls(self):
        """Even if Drive files were forged or edited out-of-band, zero mutating adapter calls occur."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50006"

        f_edited = self.adapter.create_file("okf-0002.md", "EXTERNAL OUT OF BAND EDIT", parent_id=root_id)
        f_events = self.adapter.create_file("okf-0002-events.jsonl", '{"forged":"prefix"}\n', parent_id=root_id)

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": None,
            "expected_files": {f"staged-{tx_id}-okf-0002.md": "stagedhash"},
            "pre_images": {},
            "promoted_files": ["okf-0002.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        self.adapter.reset_mutating_calls()

        # Attempt rollback
        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")
        self.assertEqual(self.adapter.mutating_calls, [])

        # Attempt rollforward
        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollforward")
        self.assertEqual(self.adapter.mutating_calls, [])

        # Drive files untouched
        self.assertEqual(self.adapter.get_file_content(f_edited.file_id), "EXTERNAL OUT OF BAND EDIT")
        self.assertEqual(self.adapter.get_file_content(f_events.file_id), '{"forged":"prefix"}\n')

    def test_adversarial_parent_snapshot_mismatch_no_mutating_calls(self):
        """Adversarial journal with mismatched parent sequence/digest causes zero mutating adapter calls."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50005"

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 999,  # Mismatched parent sequence
            "parent_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "card_id": "okf-0002",
            "predecessor_id": None,
            "expected_files": {},
            "pre_images": {},
            "promoted_files": ["okf-0002.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        self.adapter.reset_mutating_calls()

        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollforward")

        self.assertEqual(self.adapter.mutating_calls, [])
        self.assertEqual(self.authority.get_active_snapshot()["sequence"], 1)

    def test_adversarial_missing_preimage_no_mutating_calls(self):
        """Journal listing canonical file as promoted without a pre-image produces zero mutating calls."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50004"

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": "okf-0001",
            "expected_files": {},
            "pre_images": {},  # Missing pre-image for okf-0001
            "promoted_files": ["okf-0001.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        self.adapter.reset_mutating_calls()

        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")

        self.assertEqual(self.adapter.mutating_calls, [])

    def test_adversarial_crash_between_write_and_journal_update_no_mutating_calls(self):
        """File exists on Drive but promoted_files is empty in journal; zero mutating calls occur."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50003"

        f_promoted = self.adapter.create_file("okf-0002.md", "# okf-0002", parent_id=root_id)

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": None,
            "expected_files": {},
            "pre_images": {},
            "promoted_files": [],  # Empty due to crash before journal update
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        self.adapter.reset_mutating_calls()

        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")

        self.assertEqual(self.adapter.mutating_calls, [])
        # okf-0002.md must remain untouched on Drive
        self.assertEqual(self.adapter.get_file_content(f_promoted.file_id), "# okf-0002")

    def test_adversarial_duplicate_names_no_mutating_calls(self):
        """Duplicate files on Drive cause zero mutating adapter calls."""
        root_id = self.root_folder.file_id
        tx_id = "tx-c1a50002"

        f1 = self.adapter.create_file("okf-0002.md", "# okf-0002 v1", parent_id=root_id)
        f2 = self.adapter.create_file("okf-0002.md", "# okf-0002 v2", parent_id=root_id)

        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "parent_sequence": 1,
            "parent_digest": self.authority.get_active_snapshot()["digest"],
            "card_id": "okf-0002",
            "predecessor_id": None,
            "expected_files": {},
            "pre_images": {},
            "promoted_files": ["okf-0002.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.authority.journal_file.write_text(json.dumps(journal_data, indent=2), encoding="utf-8")

        self.adapter.reset_mutating_calls()

        with self.assertRaises(StorageInconsistentError):
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")

        self.assertEqual(self.adapter.mutating_calls, [])
        files_after = [f.file_id for f in self.adapter.list_files(parent_id=root_id)]
        self.assertIn(f1.file_id, files_after)
        self.assertIn(f2.file_id, files_after)

    def test_no_in_process_override_switch_exists(self):
        """Calling with allow_unverified_mutation must raise TypeError because parameter is prohibited."""
        root_id = self.root_folder.file_id
        with self.assertRaises(TypeError):
            self.authority.manual_recover_interrupted_promotion(
                root_id, action="rollback", allow_unverified_mutation=True  # type: ignore
            )

    def test_manual_recovery_validations(self):
        """Test fail-closed behavior for invalid actions and missing/corrupted journals."""
        root_id = self.root_folder.file_id

        # No active journal
        with self.assertRaises(StorageInconsistentError) as ctx_no_j:
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")
        self.assertIn("No active transaction journal found", str(ctx_no_j.exception))

        # Invalid action name
        with self.assertRaises(ValueError) as ctx_inv:
            self.authority.manual_recover_interrupted_promotion(root_id, action="invalid_action")
        self.assertIn("Invalid recovery action", str(ctx_inv.exception))

        # Corrupted journal JSON
        self.authority.journal_file.write_text("CORRUPTED NOT JSON", encoding="utf-8")
        with self.assertRaises(StorageInconsistentError) as ctx_corrupt:
            self.authority.manual_recover_interrupted_promotion(root_id, action="rollback")
        self.assertIn("Unreadable transaction journal", str(ctx_corrupt.exception))


if __name__ == "__main__":
    unittest.main()
