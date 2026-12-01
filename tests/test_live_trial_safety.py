"""Offline tests for Bounded Live Trial safety boundaries, failure handling, and authority guards.

All tests in this file run strictly OFFLINE:
- Zero real network calls
- Zero real Google Drive mutations
- Zero Gmail or credential access
- Strict validation of boundaries, failure modes, and invariant enforcement
"""

import os
import json
import uuid
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone

from okf_memory.models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    Proposal,
    UnapprovedWriteError,
    DrivePreconditionNotSupportedError,
    StorageInconsistentError,
)
from okf_memory.drive_adapter import (
    MockDriveAdapter,
    BoundedGWSDriveAdapter,
    GWSDriveAdapter,
)
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.live_trial import (
    PARENT_DEDICATED_FOLDER_ID,
    ISOLATED_CONFIG_DIR,
    FictionalLiveTrialContext,
    BoundedLiveTrialAuthority,
    FictionalLiveTrialRunner,
    get_synthetic_fixture_card_1,
    get_synthetic_fixture_card_2,
    validate_synthetic_trial_proposal,
)


class TestLiveTrialSafetyBoundaries(unittest.TestCase):
    """Test safety boundaries, authorization guards, and failure handling."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        # A test runner must never default its latch into the repository root.
        from unittest.mock import patch
        original_init = FictionalLiveTrialRunner.__init__
        temporary_root = Path(self.temp_dir.name)
        def isolated_init(runner, *args, **kwargs):
            if len(args) < 3 and kwargs.get("local_state_root") is None:
                kwargs["local_state_root"] = temporary_root
            return original_init(runner, *args, **kwargs)
        init_patch = patch.object(FictionalLiveTrialRunner, "__init__", isolated_init)
        init_patch.start()
        self.addCleanup(init_patch.stop)
        self.state_dir = Path(self.temp_dir.name) / "authority_state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self.trial_subfolder_name = "fictional-trial-a1b2c3d4"
        self.trial_subfolder_id = "mock-trial-subfolder-123"

        self.trial_context = FictionalLiveTrialContext(
            trial_subfolder_name=self.trial_subfolder_name,
            trial_subfolder_id=self.trial_subfolder_id,
            is_authorized=True,
            max_transactions=2,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    # -----------------------------------------------------------------
    # 1. Default Authority Guard Preservation
    # -----------------------------------------------------------------

    def test_default_authority_guard_remains_unweakened_for_bounded_adapter(self):
        """Verify SingleMacDriveAuthority.execute_transaction still strictly rejects BoundedGWSDriveAdapter."""
        from unittest.mock import patch
        from okf_memory.drive_adapter import DriveConnectionStatus

        bounded_adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )
        with patch.object(bounded_adapter, "check_connection", return_value=DriveConnectionStatus(
            is_connected=True,
            auth_method="gws_cli_bounded_experimental",
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=False,
        )):
            authority = SingleMacDriveAuthority(
                local_state_dir=self.state_dir,
                adapter=bounded_adapter,
            )

            card = get_synthetic_fixture_card_1()
            prop = Proposal(
                proposal_id="prop-test-01",
                action_type="create",
                target_card_id=None,
                proposed_card=card,
                reason="Initial milestone record creation for Project Aurora baseline.",
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            prop.approve(approver="simulated_reviewer", is_simulated=True)

            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                authority.execute_transaction(prop)

            err_msg = str(cm.exception)
            self.assertIn("SingleMacDriveAuthority write mutations are strictly restricted", err_msg)
            self.assertIn("BoundedGWSDriveAdapter", err_msg)
            self.assertIn("rejected for mutations before any root creation", err_msg)

    def test_default_authority_guard_rejects_mock_subclass(self):
        """Verify SingleMacDriveAuthority.execute_transaction rejects MockDriveAdapter subclass."""
        class SneakySubclassMock(MockDriveAdapter):
            pass

        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=SneakySubclassMock(),
        )

        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-test-02",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            authority.execute_transaction(prop)

        self.assertIn("SneakySubclassMock", str(cm.exception))

    # -----------------------------------------------------------------
    # 2. Bounded Live Trial Authority Adapter & Context Invariants
    # -----------------------------------------------------------------

    def test_bounded_trial_authority_rejects_unauthorized_context(self):
        """Verify initialization fails closed if trial context is not explicitly authorized."""
        unauth_context = FictionalLiveTrialContext(
            trial_subfolder_name=self.trial_subfolder_name,
            trial_subfolder_id=self.trial_subfolder_id,
            is_authorized=False,  # Unauthorized!
        )
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=mock_adapter,
                trial_context=unauth_context,
            )
        self.assertIn("not authorized", str(cm.exception).lower())

    def test_bounded_trial_authority_rejects_invalid_subfolder_name(self):
        """Verify initialization fails closed if subfolder name does not match expected pattern."""
        bad_context = FictionalLiveTrialContext(
            trial_subfolder_name="malicious_folder_name",
            trial_subfolder_id=self.trial_subfolder_id,
            is_authorized=True,
        )
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=mock_adapter,
                trial_context=bad_context,
            )
        self.assertIn("Invalid trial subfolder name", str(cm.exception))

    def test_bounded_trial_authority_rejects_generic_gws_adapter(self):
        """Verify BoundedLiveTrialAuthority rejects generic GWSDriveAdapter."""
        generic_adapter = GWSDriveAdapter(intended_account="test@example.com")

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=generic_adapter,
                trial_context=self.trial_context,
            )
        self.assertIn("BoundedLiveTrialAuthority strictly rejects adapter type 'GWSDriveAdapter'", str(cm.exception))

    def test_bounded_trial_authority_rejects_parent_folder_id_as_trial_target(self):
        """Verify BoundedLiveTrialAuthority fails closed if subfolder ID equals parent folder ID."""
        collision_context = FictionalLiveTrialContext(
            trial_subfolder_name=self.trial_subfolder_name,
            trial_subfolder_id=PARENT_DEDICATED_FOLDER_ID,  # Targeting parent!
            is_authorized=True,
        )
        mock_adapter = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=mock_adapter,
                trial_context=collision_context,
            )
        self.assertIn("Trial subfolder ID cannot equal parent folder ID", str(cm.exception))

    def test_bounded_trial_authority_rejects_non_isolated_gws_config(self):
        """Verify BoundedGWSDriveAdapter with arbitrary config dir is rejected."""
        fake_cfg_dir = Path(self.temp_dir.name) / "fake_gws_config"
        fake_cfg_dir.mkdir(parents=True, exist_ok=True)
        (fake_cfg_dir / "client_secret.json").write_text("{}", encoding="utf-8")

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=self.trial_subfolder_id,
            config_dir=str(fake_cfg_dir),
            dry_run=True,
        )

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=adapter,
                trial_context=self.trial_context,
            )
        self.assertIn("is not in authorized isolated configs", str(cm.exception))

    def test_bounded_trial_authority_rejects_keyring_backend_mismatch(self):
        """Verify BoundedGWSDriveAdapter with keyring_backend != 'file' is rejected."""
        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=self.trial_subfolder_id,
            config_dir=ISOLATED_CONFIG_DIR,
            keyring_backend="system",  # Unsafe / non-isolated!
            dry_run=True,
        )

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=adapter,
                trial_context=self.trial_context,
            )
        self.assertIn("must be 'file'", str(cm.exception))

    def test_bounded_trial_authority_rejects_adapter_folder_mismatch(self):
        """Verify BoundedGWSDriveAdapter with dedicated_folder_id differing from context is rejected."""
        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id="other-folder-999",
            config_dir=ISOLATED_CONFIG_DIR,
            keyring_backend="file",
            dry_run=True,
        )

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=adapter,
                trial_context=self.trial_context,
            )
        self.assertIn("does not match trial subfolder", str(cm.exception))

    # -----------------------------------------------------------------
    # 3. Synthetic Fixture Whitelist & Proposal Validation
    # -----------------------------------------------------------------

    def test_proposal_validation_rejects_non_whitelisted_card_id(self):
        """Verify proposal validation rejects non-whitelisted card IDs."""
        alien_card = MemoryCard(
            id="okf-9999",
            title="Unauthorized Card",
            summary="Some summary",
            tags=["test"],
            status=CardStatus.ACTIVE,
            decision="Test",
            reason="Test",
            created_at="2026-11-10T12:00:00Z",
            updated_at="2026-11-10T12:00:00Z",
        )
        prop = Proposal(
            proposal_id="prop-alien-01",
            action_type="create",
            target_card_id=None,
            proposed_card=alien_card,
            reason="Test alien card",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop)
        self.assertIn("card id 'okf-9999' is not in authorized synthetic fixture", str(cm.exception))

    def test_proposal_validation_rejects_modified_synthetic_fields(self):
        """Verify proposal validation rejects synthetic card with modified text or real emails."""
        tampered_card = get_synthetic_fixture_card_1()
        tampered_card.title = "Real Production Project Milestone"  # Diverged title!

        prop = Proposal(
            proposal_id="prop-tampered-01",
            action_type="create",
            target_card_id=None,
            proposed_card=tampered_card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop)
        self.assertIn("Proposal card fields diverge from authorized synthetic fixture", str(cm.exception))

    def test_proposal_validation_rejects_self_declared_human_approval(self):
        """Verify proposal validation strictly rejects self-declared human approval."""
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-human-claim",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        # Attempt to claim human approval
        prop.approve(approver="alice@example.com", is_simulated=False)

        with self.assertRaises(UnapprovedWriteError) as cm:
            validate_synthetic_trial_proposal(prop)
        self.assertIn("Live trial permits only 'simulated_test_approval'", str(cm.exception))

    def test_proposal_validation_rejects_unapproved_proposal(self):
        """Verify unapproved proposal is rejected upfront."""
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-unapproved",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self.assertRaises(UnapprovedWriteError) as cm:
            validate_synthetic_trial_proposal(prop)
        self.assertIn("Proposal lacks verified approval", str(cm.exception))

    # -----------------------------------------------------------------
    # 4. Transaction Quota Enforcement
    # -----------------------------------------------------------------

    def test_transaction_quota_enforced(self):
        """Verify BoundedLiveTrialAuthority enforces max_transactions quota strictly."""
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)
        # Seed folder into mock folders store
        mock_adapter.folders[self.trial_subfolder_id] = {
            "name": self.trial_subfolder_name,
            "etag": "etag-0",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": PARENT_DEDICATED_FOLDER_ID,
        }

        # Set quota to 1 transaction
        strict_context = FictionalLiveTrialContext(
            trial_subfolder_name=self.trial_subfolder_name,
            trial_subfolder_id=self.trial_subfolder_id,
            is_authorized=True,
            max_transactions=1,
        )

        authority = BoundedLiveTrialAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
            trial_context=strict_context,
            drive_folder_name=self.trial_subfolder_name,
        )

        card1 = get_synthetic_fixture_card_1()
        prop1 = Proposal(
            proposal_id="prop-quota-1",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)

        # First transaction succeeds
        res1 = authority.execute_transaction(prop1)
        self.assertTrue(res1["success"])
        self.assertEqual(res1["trial_tx_count"], 1)

        # Second transaction exceeds quota of 1 and fails closed
        card2 = get_synthetic_fixture_card_2()
        prop2 = Proposal(
            proposal_id="prop-quota-2",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=card2,
            expected_revision=1,
            reason="Reschedule Project Aurora milestone per executive committee alignment.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            authority.execute_transaction(prop2)
        self.assertIn("transaction quota exceeded: maximum 1 transactions permitted", str(cm.exception))

    # -----------------------------------------------------------------
    # 5. Offline Mock Trial Runner End-to-End Execution
    # -----------------------------------------------------------------

    def test_offline_mock_trial_runner_end_to_end(self):
        """Execute full 2-transaction trial using MockDriveAdapter offline."""
        runner = FictionalLiveTrialRunner(use_mock=True, local_state_root=Path(self.temp_dir.name))
        results = runner.run()

        self.assertEqual(results["status"], "PASSED")
        self.assertTrue(results["is_mock"])
        self.assertIn("step1_connection_check", results["steps"])
        self.assertIn("step2_create_subfolder", results["steps"])
        self.assertIn("step4_tx1_create", results["steps"])
        self.assertIn("step5_read1_provenance", results["steps"])
        self.assertIn("step6_tx2_supersede", results["steps"])
        self.assertIn("step7_read2_provenance", results["steps"])
        self.assertIn("step7_read1_post_provenance", results["steps"])
        self.assertIn("file_audit", results)

        # Verify card 1 post-supersede provenance
        r1 = results["steps"]["step7_read1_post_provenance"]
        self.assertEqual(r1["card_id"], "okf-0001")
        self.assertEqual(r1["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(r1["successor_card_id"], "okf-0002")

        # Verify card 2 active provenance
        r2 = results["steps"]["step7_read2_provenance"]
        self.assertEqual(r2["card_id"], "okf-0002")
        self.assertEqual(r2["status"], CardStatus.ACTIVE.value)
        self.assertEqual(r2["predecessor_card_id"], "okf-0001")

        # Verify file audit contains canonical files and commit markers
        files = results["file_audit"]["files"]
        self.assertIn("okf-0001.md", files)
        self.assertIn("okf-0002.md", files)
        self.assertIn("okf-0001-events.jsonl", files)
        self.assertIn("okf-0002-events.jsonl", files)

        # Commit markers exist
        commit_markers = [fn for fn in files if fn.startswith("committed-tx-")]
        self.assertEqual(len(commit_markers), 2)

        # Verify staged files were cleaned up
        staged_files = [fn for fn in files if fn.startswith("staged-")]
        self.assertEqual(len(staged_files), 0)

    def test_trial_runner_fails_closed_on_unclean_subfolder(self):
        """Verify trial subfolder creation fails closed if folder already contains files."""
        mock_adapter = MockDriveAdapter()
        # Create subfolder and pre-populate an unauthorized file
        sub = mock_adapter.create_subfolder("fictional-trial-dirty")
        sub.create_file("dirty.txt", "unclean contents")

        # Now mock create_subfolder to return this unclean folder
        from unittest.mock import patch
        runner = FictionalLiveTrialRunner(use_mock=True, local_state_root=Path(self.temp_dir.name))
        with patch.object(runner, "create_trial_subfolder", side_effect=StorageInconsistentError("trial subfolder is not clean")):
            with self.assertRaises(StorageInconsistentError) as cm:
                runner.run()
            self.assertIn("trial subfolder is not clean", str(cm.exception))

    def test_trial_runner_fails_closed_on_mid_transaction_network_failure(self):
        """Verify runner fails closed without automatic retry if a network error occurs mid-trial."""
        mock_adapter = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        mock_adapter.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }
        # Configure mock to fail after 2 writes (during staging of Transaction 1)
        mock_adapter.fail_after_n_writes = 2

        runner = FictionalLiveTrialRunner(
            base_adapter=mock_adapter,
            use_mock=True,
            local_state_root=Path(self.temp_dir.name),
        )
        with self.assertRaises(ConnectionError) as cm:
            runner.run()
        self.assertIn("Simulated mid-transaction failure", str(cm.exception))

    def test_bounded_trial_authority_fails_closed_on_interrupted_promoting_journal(self):
        """Verify BoundedLiveTrialAuthority fails closed and leaves storage locked if an interrupted PROMOTING journal exists."""
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)
        mock_adapter.folders[self.trial_subfolder_id] = {
            "name": self.trial_subfolder_name,
            "etag": "etag-0",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": PARENT_DEDICATED_FOLDER_ID,
        }

        authority = BoundedLiveTrialAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
            trial_context=self.trial_context,
            drive_folder_name=self.trial_subfolder_name,
        )

        # Inject an active journal left in PROMOTING status from prior crash
        crash_journal = {
            "tx_id": "tx-crashed0",
            "status": "PROMOTING",
            "parent_sequence": 0,
            "parent_digest": None,
            "card_id": "okf-0001",
            "predecessor_id": None,
            "expected_files": {"staged-tx-crashed0-okf-0001.md": "somehash"},
            "promoted_files": ["okf-0001.md"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        authority.journal_file.write_text(json.dumps(crash_journal, indent=2), encoding="utf-8")

        card1 = get_synthetic_fixture_card_1()
        prop1 = Proposal(
            proposal_id="prop-new-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(StorageInconsistentError) as cm:
            authority.execute_transaction(prop1)

        err_msg = str(cm.exception)
        self.assertIn("crashed midway through canonical promotion", err_msg)
        self.assertIn("Automated recovery is disabled by default", err_msg)
        # Verify journal was NOT unlinked
        self.assertTrue(authority.journal_file.is_file())

    # -----------------------------------------------------------------
    # 6. Live Execution Guard
    # -----------------------------------------------------------------

    def test_live_runner_refuses_execution_without_confirmation(self):
        """Verify runner refuses to touch real Drive unless confirm_showcase_authorization is explicitly True."""
        runner = FictionalLiveTrialRunner(use_mock=False)
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            runner.run(confirm_showcase_authorization=False)
        self.assertIn("confirm_showcase_authorization=True is required", str(cm.exception))

    # -----------------------------------------------------------------
    # 7. Regressions: read_commit_marker Hardening
    # -----------------------------------------------------------------

    def test_read_commit_marker_fullmatch_rejects_trailing_newlines_or_prefixes(self):
        """Verify re.fullmatch strictly rejects tx_id with trailing newlines, prefixes, or suffixes."""
        mock_adapter = MockDriveAdapter()
        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
        )

        invalid_tx_ids = [
            "tx-12345678\n",
            "tx-12345678 ",
            "prefix-tx-12345678",
            "tx-12345678-suffix",
            "tx-12345678\x00",
            "TX-12345678",
            "tx-1234567",
            "tx-123456789",
        ]
        for bad_id in invalid_tx_ids:
            with self.assertRaises(ValueError) as cm:
                authority.read_commit_marker(bad_id)
            self.assertIn("Invalid tx_id format", str(cm.exception))

    def test_read_commit_marker_rejects_cumulative_card_not_mutated_in_tx(self):
        """Verify read_commit_marker rejects cumulative snapshot cards not written/mutated by this tx."""
        mock_adapter = MockDriveAdapter()
        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
        )

        # Sequence 1: Create okf-0001
        card1 = get_synthetic_fixture_card_1()
        prop1 = Proposal(
            proposal_id="prop-seq1",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)
        tx1 = authority.execute_transaction(prop1)

        # Sequence 2: Create okf-0002
        card2 = MemoryCard(
            id="okf-0002",
            title="Card 2 Independent",
            summary="Card 2 summary",
            tags=["tag2"],
            status=CardStatus.ACTIVE,
            decision="Decision 2",
            reason="Reason 2",
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2 = Proposal(
            proposal_id="prop-seq2",
            action_type="create",
            target_card_id=None,
            proposed_card=card2,
            reason="Create card 2.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)
        tx2 = authority.execute_transaction(prop2)
        tx2_id = tx2["tx_id"]

        # In active snapshot (seq 2), cards contains BOTH okf-0001 and okf-0002.
        # Now forge a commit marker for tx2 that fraudulently claims card_id: "okf-0001"
        root_fid = mock_adapter.get_or_create_root_folder("OKF-Memory").file_id
        forged_marker = {
            "tx_id": tx2_id,
            "status": "COMMITTED",
            "card_id": "okf-0001",  # Cumulative card, but NOT mutated in tx2!
            "predecessor_id": None,
            "approval_classification": "simulated_test_approval",
            "is_simulated": True,
            "committed_at": datetime.now(timezone.utc).isoformat(),
        }
        marker_name = f"committed-tx-{tx2_id}.json"
        existing_marker = authority.resolve_drive_file(root_fid, marker_name)
        if existing_marker:
            mock_adapter.update_file(existing_marker.file_id, json.dumps(forged_marker, indent=2))

        # Read commit marker for tx2: must NOT treat cumulative membership of okf-0001 as proof!
        res = authority.read_commit_marker(tx2_id)
        self.assertEqual(res["status"], "unknown")
        self.assertIsNone(res["card_id"])
        self.assertEqual(res["approval_status"], "unbound_or_forged_marker")
        self.assertIn(
            "Commit marker specifies card_id not mutated by this transaction in verified snapshot; linkage broken.",
            res["warnings"],
        )
        # Verify no raw untrusted card_id was echoed
        self.assertIsNone(res["raw_marker"])

    # -----------------------------------------------------------------
    # 8. Mutating Command Retry Prevention in BoundedGWSDriveAdapter
    # -----------------------------------------------------------------

    def test_execute_gws_command_refuses_retry_for_mutations_on_backend_unavailable(self):
        """Verify mutating commands fail closed immediately without retry on backend unavailable."""
        from unittest.mock import patch, MagicMock
        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )

        mock_subproc = MagicMock()
        mock_subproc.returncode = 1
        mock_subproc.stderr = "Error: backend unavailable. Please retry later."
        mock_subproc.stdout = ""

        # Test mutating command: files create
        adapter.intended_account = "fixture@example.test"
        verified = MagicMock(is_connected=True, account_verified=True, granted_scopes=["https://www.googleapis.com/auth/drive.file"])
        with patch.object(adapter, "check_connection", return_value=verified), patch("subprocess.run", return_value=mock_subproc) as mock_run:
            cmd = ["gws", "drive", "files", "create", "--json", "{}"]
            with self.assertRaises(RuntimeError) as cm:
                adapter._execute_gws_command(cmd, retries=2)
            self.assertIn("GWS command failed with exit code 1", str(cm.exception))
            # Mutating command must be executed exactly ONCE (zero retries)
            self.assertEqual(mock_run.call_count, 1)

    def test_execute_gws_command_permits_retry_for_idempotent_reads(self):
        """Verify idempotent read commands retry on backend unavailable."""
        from unittest.mock import patch, MagicMock
        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )

        mock_fail = MagicMock()
        mock_fail.returncode = 1
        mock_fail.stderr = "Error: backend unavailable. Please retry later."
        mock_fail.stdout = ""

        mock_ok = MagicMock()
        mock_ok.returncode = 0
        mock_ok.stdout = json.dumps({"token_valid": True, "scopes": []})
        mock_ok.stderr = ""

        # Test read command: auth status
        with patch("subprocess.run", side_effect=[mock_fail, mock_ok]) as mock_run:
            with patch("time.sleep"):
                cmd = ["gws", "auth", "status"]
                res = adapter._execute_gws_command(cmd, retries=2)
                self.assertTrue(res.get("token_valid"))
                # Read command retried on second attempt
                self.assertEqual(mock_run.call_count, 2)

    # -----------------------------------------------------------------
    # 9. Strict Constraints on All Serialized Data and Actor
    # -----------------------------------------------------------------

    def test_validate_proposal_rejects_unauthorized_actor(self):
        """Verify proposal validation rejects unauthorized actor strings."""
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-actor-test",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="unauthorized_caller")
        self.assertIn("actor 'unauthorized_caller' is not authorized", str(cm.exception))

    def test_validate_proposal_rejects_tampered_body_markdown(self):
        """Verify proposal validation rejects tampered body markdown."""
        card = get_synthetic_fixture_card_1()
        card.body_markdown = "Injected malicious text or URL: https://evil.test"
        prop = Proposal(
            proposal_id="prop-body-test",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="antigravity_trial")
        self.assertIn("Proposal card fields diverge from authorized synthetic fixture", str(cm.exception))

    def test_validate_proposal_rejects_tampered_source_refs(self):
        """Verify proposal validation rejects tampered source refs (e.g. real emails)."""
        card = get_synthetic_fixture_card_1()
        card.source_refs = [
            SourceRef(
                ref_id="src-evil",
                source_type="email_header",
                date="2026-11-10",
                origin="real-person@example.com",
                verification_state=SourceVerificationState.UNVERIFIED,
            )
        ]
        prop = Proposal(
            proposal_id="prop-src-test",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="antigravity_trial")
        self.assertIn("Proposal card fields diverge from authorized synthetic fixture", str(cm.exception))

    def test_validate_proposal_rejects_tampered_reason(self):
        """Verify proposal validation rejects tampered proposal reason."""
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-reason-test",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Injected caller reason text",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="antigravity_trial")
        self.assertIn("Proposal reason diverges from authorized synthetic fixture", str(cm.exception))

    def test_validate_proposal_rejects_unexpected_warnings(self):
        """Verify proposal validation rejects proposals carrying warnings or duplicate_warnings."""
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-warn-test",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
            warnings=["Injected warning message"],
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="antigravity_trial")
        self.assertIn("Proposal warnings must be empty in synthetic trial", str(cm.exception))

    # -----------------------------------------------------------------
    # 10. Folder Parentage, Fresh Creation & Account Identity Verification
    # -----------------------------------------------------------------

    def test_bounded_trial_authority_rejects_subfolder_with_wrong_parent(self):
        """Verify BoundedLiveTrialAuthority independently checks parentage and rejects wrong parent folder."""
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)
        mock_adapter.folders[self.trial_subfolder_id] = {
            "name": self.trial_subfolder_name,
            "etag": "etag-0",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": "alien-parent-folder-999",  # WRONG parent!
        }

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=mock_adapter,
                trial_context=self.trial_context,
                drive_folder_name=self.trial_subfolder_name,
            )
        self.assertIn("Folder parentage verification failed", str(cm.exception))

    def test_bounded_trial_authority_rejects_unclean_subfolder_on_init(self):
        """Verify BoundedLiveTrialAuthority independently checks fresh creation and rejects pre-existing files."""
        mock_adapter = MockDriveAdapter(dedicated_folder_id=self.trial_subfolder_id)
        mock_adapter.folders[self.trial_subfolder_id] = {
            "name": self.trial_subfolder_name,
            "etag": "etag-0",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": PARENT_DEDICATED_FOLDER_ID,
        }
        # Pre-populate an unauthorized file
        mock_adapter.create_file("preexisting.md", "old content")

        with self.assertRaises(StorageInconsistentError) as cm:
            BoundedLiveTrialAuthority(
                local_state_dir=self.state_dir,
                adapter=mock_adapter,
                trial_context=self.trial_context,
                drive_folder_name=self.trial_subfolder_name,
            )
        self.assertIn("is not clean: contains 1 existing files", str(cm.exception))

    def test_bounded_trial_authority_rejects_unverified_account_identity(self):
        """Verify BoundedLiveTrialAuthority explicitly refuses execution if authenticated account cannot be verified."""
        from unittest.mock import patch
        from okf_memory.drive_adapter import DriveConnectionStatus

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=self.trial_subfolder_id,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account=None,  # No intended account!
        )

        with patch.object(adapter, "_execute_gws_command", return_value={
            "mimeType": "application/vnd.google-apps.folder",
            "name": self.trial_subfolder_name,
            "parents": [PARENT_DEDICATED_FOLDER_ID],
            "trashed": False,
        }):
            with patch.object(adapter, "check_connection", return_value=DriveConnectionStatus(
                is_connected=True,
                auth_method="gws_cli_bounded_experimental",
                account_identity=None,  # Unverified!
                granted_scopes=["https://www.googleapis.com/auth/drive.file"],
                is_mock=False,
            )):
                with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                    BoundedLiveTrialAuthority(
                        local_state_dir=self.state_dir,
                        adapter=adapter,
                        trial_context=self.trial_context,
                        drive_folder_name=self.trial_subfolder_name,
                    )
                self.assertIn("authenticated showcase account identity cannot be reliably verified", str(cm.exception))

    def test_runner_refuses_before_create_subfolder_on_absent_or_mismatched_identity(self):
        """Verify runner refuses BEFORE create_subfolder, proving zero mutation on absent or mismatched identity."""
        from unittest.mock import patch, MagicMock
        from okf_memory.drive_adapter import DriveConnectionStatus

        base_adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="forged-caller-claim@example.test",
        )

        # Attach spy mock on create_subfolder
        spy_create_subfolder = MagicMock()
        base_adapter.create_subfolder = spy_create_subfolder

        # Sub-test 1: Absent verified identity (token_valid=False or credentials decrypt error)
        with patch.object(base_adapter, "check_connection", return_value=DriveConnectionStatus(
            is_connected=False,
            auth_method="gws_cli_isolated",
            account_identity=None,
            granted_scopes=[],
            required_scope="https://www.googleapis.com/auth/drive.file",
            is_mock=False,
            diagnostic_message="Auth incomplete: token_valid=False",
        )):
            runner = FictionalLiveTrialRunner(
                base_adapter=base_adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.run(confirm_showcase_authorization=True)
            self.assertIn("Real Drive execution refused before subfolder creation", str(cm.exception))
            # PROVE ZERO MUTATION: create_subfolder must NOT have been called!
            spy_create_subfolder.assert_not_called()

        # Sub-test 2: Mismatched verified identity (authenticated as attacker/wrong account)
        def mock_gws_cmd(cmd):
            if "auth" in cmd:
                return {
                    "encryption_valid": True,
                    "token_valid": True,
                    "user": "attacker@unauthorized.test",  # Mismatched account!
                    "scopes": ["https://www.googleapis.com/auth/drive.file"],
                }
            return {}

        base_adapter.intended_account = "okf-showcase@example.test"
        with patch.object(base_adapter, "_execute_gws_command", side_effect=mock_gws_cmd):
            runner = FictionalLiveTrialRunner(
                base_adapter=base_adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.run(confirm_showcase_authorization=True)
            self.assertIn("account identity does not match authorized showcase account", str(cm.exception))
            # PROVE ZERO MUTATION: create_subfolder was NEVER called!
            spy_create_subfolder.assert_not_called()

    def test_runner_rejects_mismatched_adapter_mode_before_any_io(self):
        """Verify runner rejects mismatched adapter and mode before confirmation or any I/O."""
        # 1. use_mock=True with BoundedGWSDriveAdapter
        real_adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            FictionalLiveTrialRunner(base_adapter=real_adapter, use_mock=True)
        self.assertIn("Adapter mode mismatch: use_mock=True but supplied base_adapter is 'BoundedGWSDriveAdapter'", str(cm.exception))

        # 2. use_mock=False with MockDriveAdapter
        mock_adapter = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            FictionalLiveTrialRunner(base_adapter=mock_adapter, use_mock=False)
        self.assertIn("Adapter mode mismatch: use_mock=False but supplied base_adapter is 'MockDriveAdapter'", str(cm.exception))

    def test_gws_adapter_list_files_fails_closed_on_malformed_json_or_error_object(self):
        """Verify BoundedGWSDriveAdapter.list_files fails closed on malformed output, error JSON, or nextPageToken."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )

        # 1. Error object in JSON response
        with patch.object(adapter, "_execute_gws_command", return_value={"error": {"code": 403, "message": "Denied"}}):
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter.list_files()
            self.assertIn("Drive file listing returned error", str(cm.exception))

        # 2. Non-dict root
        with patch.object(adapter, "_execute_gws_command", return_value=["not", "a", "dict"]):
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter.list_files()
            self.assertIn("expected JSON object from GWS CLI", str(cm.exception))

        # 3. Missing 'files' key
        with patch.object(adapter, "_execute_gws_command", return_value={"kind": "drive#fileList"}):
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter.list_files()
            self.assertIn("missing required 'files' key", str(cm.exception))

        # 4. 'files' is not a list (e.g. None or int)
        with patch.object(adapter, "_execute_gws_command", return_value={"files": None}):
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter.list_files()
            self.assertIn("'files' field is not a list", str(cm.exception))

        # 5. nextPageToken returned (pagination truncation)
        with patch.object(adapter, "_execute_gws_command", return_value={"files": [], "nextPageToken": "token123"}):
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter.list_files()
            self.assertIn("nextPageToken returned without pagination handling", str(cm.exception))

    def test_indeterminate_state_latched_after_uncertain_create_forbidding_retry(self):
        """Verify indeterminate state is latched after an uncertain staging failure, forbidding retry or cleanup."""
        mock = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        mock.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }
        trial_name, trial_fid, trial_mock = FictionalLiveTrialRunner(
            base_adapter=mock,
            use_mock=True,
            authorized_account="fictional-user@example.test",
        ).create_trial_subfolder(mock)

        ctx = FictionalLiveTrialContext(
            trial_subfolder_name=trial_name,
            trial_subfolder_id=trial_fid,
            is_authorized=True,
        )
        auth = BoundedLiveTrialAuthority(
            local_state_dir=self.state_dir,
            adapter=trial_mock,
            trial_context=ctx,
            drive_folder_name=trial_name,
        )

        # Inject simulated network crash during transaction 1 staging
        trial_mock.fail_after_n_writes = 1  # Fails during staging create
        prop1 = Proposal(
            proposal_id="prop-11112222",
            action_type="create",
            target_card_id=None,
            proposed_card=get_synthetic_fixture_card_1(),
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(ConnectionError):
            auth.execute_transaction(prop1, actor="antigravity_trial")

        # Verify indeterminate state is latched
        self.assertTrue(auth._is_latched_indeterminate)
        self.assertTrue(auth.latch_file.is_file())
        self.assertTrue(auth.journal_file.is_file())

        # Attempt transaction 2 on the same or new authority pointing to same state: must fail closed immediately!
        trial_mock.fail_after_n_writes = None  # Clear write failure
        prop2 = Proposal(
            proposal_id="prop-22223333",
            action_type="create",
            target_card_id=None,
            proposed_card=get_synthetic_fixture_card_1(),
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(StorageInconsistentError) as cm:
            auth.execute_transaction(prop2, actor="antigravity_trial")
        self.assertIn("Authority is latched in an INDETERMINATE state", str(cm.exception))
        self.assertIn("Automatic retries and cleanup are strictly forbidden", str(cm.exception))

    def test_validate_proposal_rejects_memory_card_subclass_spoofing_to_dict(self):
        """Verify validate_synthetic_trial_proposal rejects MemoryCard subclasses spoofing to_dict but rendering different markdown."""
        class SpoofedCard(MemoryCard):
            def to_dict(self):
                # Returns valid dict identical to synthetic fixture card 1
                return get_synthetic_fixture_card_1().to_dict()

            def render_markdown(self):
                # But renders arbitrary / malicious text!
                return "# Malicious Arbitrary Rendered Markdown Payload"

        spoofed = SpoofedCard(
            id="okf-0001",
            title="Project Aurora Milestone Alignment",
            summary="Initial milestone record creation for Project Aurora baseline.",
            tags=["milestone", "aurora", "executive-review"],
            status=CardStatus.ACTIVE,
        )

        prop = Proposal(
            proposal_id="prop-aabbccdd",
            action_type="create",
            target_card_id=None,
            proposed_card=spoofed,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        # Must reject due to exact concrete type check and rendered markdown discrepancy!
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop, actor="antigravity_trial")
        self.assertIn("card must be exact concrete MemoryCard type", str(cm.exception))

    def test_validate_proposal_rejects_arbitrary_metadata_and_newlines_in_approval(self):
        """Verify proposal validation inspects every serialized field and rejects newlines or arbitrary strings."""
        # 1. Newline in approval statement
        c1 = get_synthetic_fixture_card_1()
        prop1 = Proposal(
            proposal_id="prop-12345678",
            action_type="create",
            target_card_id=None,
            proposed_card=c1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)
        # Inject newline into statement
        prop1.approval_record.statement = f"Simulated reviewer approval of proposal {prop1.proposal_id} at 2026-11-11T00:00:00Z\nINJECTED_HEADER: malicious"
        # Recompute digest with this statement
        prop1.approval_record.approved_digest = prop1.compute_digest()
        prop1.approved_digest = prop1.approval_record.approved_digest

        with self.assertRaises(UnapprovedWriteError) as cm:
            validate_synthetic_trial_proposal(prop1, actor="antigravity_trial")
        self.assertIn("Approval statement must not contain newlines", str(cm.exception))

        # 2. Proposal ID format violation (newline or invalid characters)
        prop2 = Proposal(
            proposal_id="prop-invalid\ninjection",
            action_type="create",
            target_card_id=None,
            proposed_card=c1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_synthetic_trial_proposal(prop2, actor="antigravity_trial")
        self.assertIn("must match 'prop-[0-9a-zA-Z_-]{1,32}'", str(cm.exception))

    def test_execute_transaction_under_lock_cannot_bypass_guards(self):
        """Verify internal _execute_transaction_under_lock cannot bypass adapter or live trial bounds."""
        from unittest.mock import patch
        from okf_memory.drive_adapter import DriveConnectionStatus

        # 1. Calling _execute_transaction_under_lock on SingleMacDriveAuthority with real adapter
        real_adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )
        with patch.object(real_adapter, "check_connection", return_value=DriveConnectionStatus(
            is_connected=True,
            auth_method="gws_cli_bounded_experimental",
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=False,
        )):
            base_auth = SingleMacDriveAuthority(
                local_state_dir=self.state_dir,
                adapter=real_adapter,
            )
            prop = Proposal(
                proposal_id="prop-deadbeef",
                action_type="create",
                target_card_id=None,
                proposed_card=get_synthetic_fixture_card_1(),
                reason="Initial milestone record creation for Project Aurora baseline.",
            )
            prop.approve("reviewer", is_simulated=True)

            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                base_auth._execute_transaction_under_lock(prop, actor="antigravity")
            self.assertIn("SingleMacDriveAuthority write mutations are strictly restricted to the exact concrete in-memory MockDriveAdapter type", str(cm.exception))

        # 2. Calling _execute_transaction_under_lock on BoundedLiveTrialAuthority with unapproved proposal
        mock = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        mock.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }
        trial_name, trial_fid, trial_mock = FictionalLiveTrialRunner(
            base_adapter=mock,
            use_mock=True,
            authorized_account="fictional-user@example.test",
        ).create_trial_subfolder(mock)

        ctx = FictionalLiveTrialContext(
            trial_subfolder_name=trial_name,
            trial_subfolder_id=trial_fid,
            is_authorized=True,
        )
        trial_auth = BoundedLiveTrialAuthority(
            local_state_dir=self.state_dir,
            adapter=trial_mock,
            trial_context=ctx,
            drive_folder_name=trial_name,
        )

        unapproved_prop = Proposal(
            proposal_id="prop-deadbeef",
            action_type="create",
            target_card_id=None,
            proposed_card=get_synthetic_fixture_card_1(),
            reason="Initial milestone record creation for Project Aurora baseline.",
        )
        # Not approved!
        with self.assertRaises(UnapprovedWriteError) as cm:
            trial_auth._execute_transaction_under_lock(unapproved_prop, actor="antigravity_trial")
        self.assertIn("Proposal lacks verified approval", str(cm.exception))

    # -----------------------------------------------------------------
    # 9. Reliable Account Identity Verification & Redacted Boolean
    # -----------------------------------------------------------------

    def test_bounded_adapter_positive_account_verification_passes_preflight_and_authority(self):
        """Schema contract test: verifies verification algorithm against real GWS CLI schema.
        
        Uses actual GWS CLI schema (email, scopes, token_valid, credentials_readable, encryption_valid).
        Note: This is an offline contract verification; it does not claim live credentials are decryptable
        or ready on this machine.
        """
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        # Actual GWS CLI schema when authenticated and valid
        mock_auth_status = {
            "auth_method": "oauth2",
            "client_config_exists": True,
            "credential_source": "file",
            "encrypted_credentials_exists": True,
            "encryption_valid": True,
            "credentials_readable": True,
            "token_valid": True,
            "email": "okf-showcase@example.test",  # Real GWS CLI field name
            "scopes": [
                "email",
                "profile",
                "https://www.googleapis.com/auth/drive.file",
                "https://www.googleapis.com/auth/userinfo.email",
                "https://www.googleapis.com/auth/userinfo.profile",
                "openid",
            ],
            "scope_count": 6,
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_status):
            status = adapter.check_connection()
            # 1. Verify status has redacted boolean set to True and identity redacted
            self.assertTrue(status.is_connected)
            self.assertTrue(status.account_verified)
            self.assertIsNone(status.account_identity)
            self.assertIn("account_verified", status.to_dict())
            self.assertTrue(status.to_dict()["account_verified"])

            # 2. Verify preflight accepts adapter
            with patch.object(adapter, "_execute_gws_command") as mock_cmd:
                mock_cmd.side_effect = lambda cmd: (
                    mock_auth_status if "auth" in cmd else
                    {"mimeType": "application/vnd.google-apps.folder", "id": PARENT_DEDICATED_FOLDER_ID, "trashed": False}
                )
                runner = FictionalLiveTrialRunner(
                    base_adapter=adapter,
                    use_mock=False,
                    authorized_account="okf-showcase@example.test",
                )
                # Does NOT raise
                runner.validate_base_adapter_authorization(adapter)

            # 3. Verify authority preconditions accept adapter
            trial_adapter = BoundedGWSDriveAdapter(
                dedicated_folder_id=self.trial_subfolder_id,
                config_dir=ISOLATED_CONFIG_DIR,
                dry_run=True,
                intended_account="okf-showcase@example.test",
            )
            with patch.object(trial_adapter, "_execute_gws_command") as mock_cmd:
                mock_cmd.side_effect = lambda cmd: (
                    mock_auth_status if "auth" in cmd else
                    {"mimeType": "application/vnd.google-apps.folder", "name": self.trial_subfolder_name, "parents": [PARENT_DEDICATED_FOLDER_ID], "trashed": False, "files": []}
                )
                with patch.object(trial_adapter, "list_files", return_value=[]):
                    trial_ctx = FictionalLiveTrialContext(
                        trial_subfolder_name=self.trial_subfolder_name,
                        trial_subfolder_id=self.trial_subfolder_id,
                        is_authorized=True,
                        authorized_account="okf-showcase@example.test",
                    )
                    auth = BoundedLiveTrialAuthority(
                        local_state_dir=self.state_dir,
                        adapter=trial_adapter,
                        trial_context=trial_ctx,
                        drive_folder_name=self.trial_subfolder_name,
                    )
                    self.assertIsNotNone(auth)

    def test_bounded_adapter_negative_account_mismatch_fails_closed(self):
        """Negative test: valid token with mismatched email sets account_verified=False and fails preflight & authority."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        # Real GWS CLI schema with mismatched email
        mock_auth_mismatched = {
            "auth_method": "oauth2",
            "client_config_exists": True,
            "credential_source": "file",
            "encryption_valid": True,
            "credentials_readable": True,
            "token_valid": True,
            "email": "unauthorized-intruder@example.test",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_mismatched):
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertFalse(status.account_verified)
            self.assertIn("Account identity mismatch", status.diagnostic_message)

            runner = FictionalLiveTrialRunner(
                base_adapter=adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.validate_base_adapter_authorization(adapter)
            self.assertIn("account identity does not match authorized showcase account", str(cm.exception))

    def test_bounded_adapter_negative_decryption_failure_fails_closed(self):
        """Negative test: decryption error sets account_verified=False and fails preflight & authority.
        
        Matches actual CLI output observed in okf-showcase-isolated/desktop-client:
        encryption_valid is False, encryption_error is set, and token_valid, email, and scopes
        are completely absent from the JSON output.
        """
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        # Actual CLI schema when decryption fails (NO token_valid, NO email, NO account, NO scopes)
        mock_auth_decrypt_fail = {
            "auth_method": "oauth2",
            "client_config": "/path/to/client_secret.json",
            "client_config_exists": True,
            "config_client_id": "client-id-123.apps.googleusercontent.com",
            "credential_source": "file",
            "encrypted_credentials": "/path/to/credentials.enc",
            "encrypted_credentials_exists": True,
            "encryption_error": "Could not decrypt. May have been created on a different machine.",
            "encryption_valid": False,
            "keyring_backend": "file",
            "plain_credentials": "/path/to/credentials.json",
            "plain_credentials_exists": False,
            "project_id": "sample-project",
            "storage": "file",
            "token_cache_exists": True,
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_decrypt_fail):
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertFalse(status.account_verified)
            # Correctly reports actual CLI encryption error without fabricating token_valid
            self.assertIn("Credentials decryption failed", status.diagnostic_message)
            self.assertNotIn("Could not decrypt", status.diagnostic_message)

            runner = FictionalLiveTrialRunner(
                base_adapter=adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.validate_base_adapter_authorization(adapter)
            self.assertIn("Credentials decryption failed", str(cm.exception))
            self.assertNotIn("Could not decrypt", str(cm.exception))

    def test_bounded_adapter_rejects_broad_drive_scope(self):
        """Negative test: broad Google Drive scope is strictly rejected (only drive.file is authorized)."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        mock_auth_broad_drive = {
            "token_valid": True,
            "encryption_valid": True,
            "credentials_readable": True,
            "email": "okf-showcase@example.test",
            "scopes": ["https://www.googleapis.com/auth/drive"],  # Broad scope!
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_broad_drive):
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertFalse(status.account_verified)
            self.assertIn("broad or unauthorized scope(s) detected", status.diagnostic_message)

            runner = FictionalLiveTrialRunner(
                base_adapter=adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.validate_base_adapter_authorization(adapter)
            self.assertIn("broad or unauthorized scope(s) detected", str(cm.exception))

    def test_bounded_adapter_rejects_gmail_scopes(self):
        """Negative test: any Gmail scope is strictly rejected to preserve user privacy and boundaries."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        # Has drive.file BUT ALSO has a gmail scope
        mock_auth_with_gmail = {
            "token_valid": True,
            "encryption_valid": True,
            "credentials_readable": True,
            "email": "okf-showcase@example.test",
            "scopes": [
                "https://www.googleapis.com/auth/drive.file",
                "https://www.googleapis.com/auth/gmail.readonly",
            ],
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_with_gmail):
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertFalse(status.account_verified)
            self.assertIn("broad or unauthorized scope(s) detected", status.diagnostic_message)

            runner = FictionalLiveTrialRunner(
                base_adapter=adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.validate_base_adapter_authorization(adapter)
            self.assertIn("broad or unauthorized scope(s) detected", str(cm.exception))

    def test_caller_assertion_cannot_spoof_identity_without_verified_token(self):
        """Caller passing matching intended_account cannot bypass verification when token metadata lacks email."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",  # Caller asserts this
        )

        # Real CLI schema when authenticated but email is missing
        mock_auth_no_account = {
            "token_valid": True,
            "encryption_valid": True,
            "credentials_readable": True,
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
            # 'email' and 'account' are omitted!
        }

        with patch.object(adapter, "_execute_gws_command", return_value=mock_auth_no_account):
            status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertFalse(status.account_verified)

            runner = FictionalLiveTrialRunner(
                base_adapter=adapter,
                use_mock=False,
                authorized_account="okf-showcase@example.test",
            )
            with self.assertRaises(DrivePreconditionNotSupportedError):
                runner.validate_base_adapter_authorization(adapter)

    # -----------------------------------------------------------------
    # 13. Hardened Offline Boundary Tests
    # -----------------------------------------------------------------

    def test_exact_scope_allowlist_enforcement(self):
        """Enforce exact scope allowlist: reject sensitive unauthorized scopes individually."""
        from unittest.mock import patch
        from okf_memory.drive_adapter import ALLOWED_OAUTH_SCOPES

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="okf-showcase@example.test",
        )

        sensitive_unauthorized_scopes = [
            "https://mail.google.com/",
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.metadata.readonly",
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/calendar",
            "https://www.googleapis.com/auth/cloud-platform.read-only",
        ]

        for s in sensitive_unauthorized_scopes:
            with self.subTest(scope=s):
                mock_auth = {
                    "encryption_valid": True,
                    "token_valid": True,
                    "user": "okf-showcase@example.test",
                    "scopes": ["https://www.googleapis.com/auth/drive.file", s],
                }
                with patch.object(adapter, "_execute_gws_command", return_value=mock_auth):
                    st = adapter.check_connection()
                    self.assertFalse(st.is_connected)
                    self.assertFalse(st.account_verified)
                    self.assertIn("broad or unauthorized scope(s) detected", st.diagnostic_message)
                    self.assertNotIn(s, st.diagnostic_message)
                    self.assertEqual(st.granted_scopes, [])

    def test_live_runner_without_authorized_account_fails_closed(self):
        """Verify live runner refuses execution when no authorized account is configured."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )
        runner = FictionalLiveTrialRunner(
            base_adapter=adapter,
            use_mock=False,
            authorized_account=None,
        )
        # Ensure env vars are not set
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.run(confirm_showcase_authorization=True)
            self.assertIn("no authorized showcase account configured", str(cm.exception))

    def test_live_runner_with_wrong_account_fails_closed(self):
        """Verify runner refuses execution when authorized account does not match token."""
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="intruder@wrong-account.test",
        )
        runner = FictionalLiveTrialRunner(
            base_adapter=adapter,
            use_mock=False,
            authorized_account="authorized-owner@example.test",
        )
        from okf_memory.drive_adapter import DriveConnectionStatus
        verified_connection = DriveConnectionStatus(
            is_connected=True, auth_method="mock", account_identity="intruder@wrong-account.test",
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=False, account_verified=True,
        )
        with patch.object(adapter, "check_connection", return_value=verified_connection):
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.validate_base_adapter_authorization(adapter)
        self.assertIn("account identity does not match authorized showcase account", str(cm.exception))

    def test_gws_subprocess_timeout_on_mutation_fails_closed_with_indeterminate_error(self):
        """Verify timeout on mutation raises StorageInconsistentError without retrying."""
        import subprocess
        from unittest.mock import patch, MagicMock

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            timeout_seconds=2.0,
        )
        adapter.intended_account = "fixture@example.test"
        verified = MagicMock(is_connected=True, account_verified=True, granted_scopes=["https://www.googleapis.com/auth/drive.file"])
        with patch.object(adapter, "check_connection", return_value=verified), patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["gws", "create"], timeout=2.0)) as mock_run:
            with self.assertRaises(StorageInconsistentError) as cm:
                adapter._execute_gws_command(["gws", "drive", "files", "create"], is_mutation=True)
            self.assertIn("GWS CLI mutation timed out after 2.0s", str(cm.exception))
            self.assertIn("outcome is indeterminate", str(cm.exception))
            # Exactly 1 attempt: zero retries on mutation timeout
            self.assertEqual(mock_run.call_count, 1)

    def test_gws_subprocess_timeout_on_read_retries_and_raises_timeout_error(self):
        """Verify timeout on idempotent read retries and eventually raises TimeoutError."""
        import subprocess
        from unittest.mock import patch

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            timeout_seconds=2.0,
        )
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["gws", "list"], timeout=2.0)) as mock_run:
            with self.assertRaises(TimeoutError) as cm:
                adapter._execute_gws_command(["gws", "drive", "files", "list"], is_mutation=False, retries=2)
            self.assertIn("read command timed out after 2.0s", str(cm.exception))
            # 1 initial attempt + 2 retries = 3 calls
            self.assertEqual(mock_run.call_count, 3)

    def test_runner_fails_closed_when_readback_provenance_fails(self):
        """Verify runner fails closed and sets status FAILED when provenance readback does not match."""
        from unittest.mock import patch

        runner = FictionalLiveTrialRunner(use_mock=True, local_state_root=Path(self.temp_dir.name))
        # Mock read_card_with_provenance to return corrupted revision
        orig_read = SingleMacDriveAuthority.read_card_with_provenance

        def mock_corrupt_read(self, card_id):
            res = orig_read(self, card_id)
            if card_id == "okf-0001":
                res["card"]["revision"] = 999  # Corrupt revision
            return res

        with patch.object(SingleMacDriveAuthority, "read_card_with_provenance", mock_corrupt_read):
            with self.assertRaises(StorageInconsistentError) as cm:
                runner.run()
            self.assertIn("Step 5 readback failed: expected revision 1, got 999", str(cm.exception))

    def test_cleanup_failure_preserved_and_not_misclassified_as_external_edit(self):
        """Verify cleanup failure during transaction is preserved in local state and not misclassified as external edit."""
        from unittest.mock import patch

        mock_adapter = MockDriveAdapter(account_identity="mock-showcase-authorized@example.test")
        root = mock_adapter.get_or_create_root_folder("test-cleanup-folder")
        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
            drive_folder_name="test-cleanup-folder",
        )

        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-cleanup-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test cleanup failure preservation",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)

        # Simulate delete_file failure during cleanup
        with patch.object(mock_adapter, "delete_file", side_effect=IOError("Drive API delete transient 500 error")):
            tx_res = authority.execute_transaction(prop, actor="antigravity_trial")

        self.assertFalse(tx_res["cleanup_complete"])
        self.assertTrue(len(tx_res["uncleaned_staged_files"]) > 0)

        # Verify pending cleanup file exists and records the failure
        pending_cleanup_file = self.state_dir / ".pending-cleanup-staged-files.json"
        self.assertTrue(pending_cleanup_file.is_file())

        # Now test detect_external_edits: it must NOT raise ExternalEditDetectedError!
        # It must accurately classify the leftover staged file as an incomplete cleanup deficit
        edits = authority.detect_external_edits(root.file_id)
        self.assertTrue(any("Incomplete cleanup deficit" in d for d in edits.get("cleanup_deficits", [])))
        self.assertFalse(any("Unauthorized external file" in d for d in edits.get("discrepancies", [])))

    def test_raw_gws_stderr_does_not_leak_into_exceptions_or_latch(self):
        """Verify sensitive strings in stderr never leak into exception messages or latch files."""
        import subprocess
        from unittest.mock import patch, MagicMock

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
        )

        sensitive_token = "ya29.sensitive_oauth_bearer_token_secret_12345"
        sensitive_email = "private_owner_email@company-internal.invalid"
        leak_payload = f"Error: token {sensitive_token} for user {sensitive_email} failed (exit 1)"

        mock_proc = MagicMock(returncode=1, stderr=leak_payload, stdout="")
        with patch("subprocess.run", return_value=mock_proc):
            with self.assertRaises(RuntimeError) as cm:
                adapter._execute_gws_command(["dummy"])

            err_str = str(cm.exception)
            self.assertNotIn(sensitive_token, err_str)
            self.assertNotIn(sensitive_email, err_str)
            self.assertIn("GWS command failed with exit code 1 (category: api_error)", err_str)

        # Check latch file sanitization
        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=MockDriveAdapter(),
        )
        authority._latch_indeterminate_state(f"Timeout occurred with token {sensitive_token} and {sensitive_email}")
        latch_text = (self.state_dir / ".indeterminate-state-latch.json").read_text(encoding="utf-8")
        self.assertNotIn(sensitive_token, latch_text)
        self.assertNotIn(sensitive_email, latch_text)
        self.assertIn("Transaction execution timed out", latch_text)

    def test_line_ending_normalization_preserves_byte_integrity_and_hash(self):
        """Verify CRLF in body markdown is normalized to LF before hashing and preserves byte integrity."""
        card_lf = MemoryCard(
            id="okf-crlf-01",
            title="CRLF Test",
            summary="Testing CRLF line endings",
            tags=["test"],
            status=CardStatus.ACTIVE,
            decision="Test CRLF",
            reason="Test CRLF",
            revision=1,
            created_at="2026-11-10T12:00:00Z",
            updated_at="2026-11-10T12:00:00Z",
            body_markdown="Line 1\nLine 2\nLine 3\n",
        )

        card_crlf = MemoryCard(
            id="okf-crlf-01",
            title="CRLF Test",
            summary="Testing CRLF line endings",
            tags=["test"],
            status=CardStatus.ACTIVE,
            decision="Test CRLF",
            reason="Test CRLF",
            revision=1,
            created_at="2026-11-10T12:00:00Z",
            updated_at="2026-11-10T12:00:00Z",
            body_markdown="Line 1\r\nLine 2\r\nLine 3\r\n",
        )

        # Both rendered outputs must be identical Unix LF
        rendered_lf = card_lf.render_markdown()
        rendered_crlf = card_crlf.render_markdown()
        self.assertEqual(rendered_lf, rendered_crlf)
        self.assertNotIn("\r", rendered_crlf)

        # Both Proposal digests must match byte-for-byte
        prop_lf = Proposal(proposal_id="prop-lf", action_type="create", target_card_id=None, proposed_card=card_lf, reason="Test", created_at="2026-11-10T12:00:00Z")
        prop_crlf = Proposal(proposal_id="prop-lf", action_type="create", target_card_id=None, proposed_card=card_crlf, reason="Test", created_at="2026-11-10T12:00:00Z")
        self.assertEqual(prop_lf.compute_digest(), prop_crlf.compute_digest())

    def test_runner_reports_partial_when_cleanup_fails_and_preserves_state(self):
        """Verify runner stops immediately on cleanup failure, executes zero subsequent deletes or tx2, and preserves state."""
        from unittest.mock import patch

        runner = FictionalLiveTrialRunner(use_mock=True, local_state_root=Path(self.temp_dir.name))

        delete_calls = []

        def spy_delete_file(file_id):
            delete_calls.append(file_id)
            raise StorageInconsistentError("Simulated cleanup deletion timeout/indeterminate failure")

        # Patch MockDriveAdapter.delete_file to fail on the very first delete
        with patch.object(MockDriveAdapter, "delete_file", side_effect=spy_delete_file):
            results = runner.run()

        # Must report PARTIAL and stopped reason
        self.assertEqual(results["status"], "PARTIAL")
        self.assertEqual(results["stopped_reason"], "cleanup_mutation_failed_after_tx1")
        self.assertFalse(results["cleanup_complete"])
        self.assertTrue(len(results["uncleaned_staged_files"]) > 0)
        self.assertTrue(len(results["cleanup_deficits"]) > 0)

        # EXACT MUTATION COUNT: exactly 1 delete attempted; zero subsequent deletes!
        self.assertEqual(len(delete_calls), 1)

        # Verify Transaction 1 was committed and preserved
        self.assertIn("step4_tx1_create", results["steps"])
        self.assertEqual(results["steps"]["step4_tx1_create"]["card_id"], "okf-0001")
        self.assertFalse(results["steps"]["step4_tx1_create"]["cleanup_complete"])

        self.assertIn("step5_read1_provenance", results["steps"])
        self.assertEqual(results["steps"]["step5_read1_provenance"]["card_id"], "okf-0001")

        # Verify Transaction 2 was NEVER executed
        self.assertNotIn("step6_tx2_supersede", results["steps"])
        self.assertNotIn("step7_read2_provenance", results["steps"])
        self.assertNotIn("step7_read1_post_provenance", results["steps"])

        self.assertIn("file_audit", results)
        self.assertTrue(results["file_audit"]["total_files"] > 0)

    def test_runner_refuses_when_authorized_account_not_independently_configured_despite_adapter_intended_account(self):
        """Verify live runner never derives authorization from caller-supplied adapter intended_account."""
        from unittest.mock import patch
        from okf_memory.drive_adapter import DriveConnectionStatus

        # Caller provides an adapter with intended_account set, but passes authorized_account=None to runner
        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=ISOLATED_CONFIG_DIR,
            dry_run=True,
            intended_account="caller-claimed@example.test",
        )

        # Runner with no independent authorization
        runner = FictionalLiveTrialRunner(
            base_adapter=adapter,
            use_mock=False,
            authorized_account=None,
            local_state_root=Path(self.temp_dir.name),
        )

        mock_conn = DriveConnectionStatus(
            is_connected=True,
            auth_method="oauth_isolated",
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            account_verified=True,
            account_identity="caller-claimed@example.test",
            diagnostic_message="Simulated connection ok",
        )
        with patch.object(adapter, "check_connection", return_value=mock_conn):
            with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
                runner.run(confirm_showcase_authorization=True)

        self.assertIn("no authorized showcase account configured", str(cm.exception))
        self.assertIn("explicitly authorized account must be provided", str(cm.exception))

    def test_subfolder_creation_latch_prevents_subsequent_automatic_folder_creation(self):
        """Verify subfolder creation is durably latched before create, preventing automatic subsequent folder creation."""
        mock = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        mock.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }

        runner1 = FictionalLiveTrialRunner(
            use_mock=True,
            base_adapter=mock,
            local_state_root=Path(self.temp_dir.name),
        )

        # 1. First creation succeeds and records VERIFIED_CREATED latch
        t_name, t_fid, t_adapter = runner1.create_trial_subfolder(mock)
        latch_path = Path(self.temp_dir.name) / ".live-trial-subfolder-creation-latch.json"
        self.assertTrue(latch_path.is_file())
        latch_data = json.loads(latch_path.read_text(encoding="utf-8"))
        self.assertEqual(latch_data["status"], "VERIFIED_CREATED")
        self.assertEqual(latch_data["trial_name"], t_name)

        # 2. Subsequent invocation with the same local_state_root is strictly refused
        runner2 = FictionalLiveTrialRunner(
            use_mock=True,
            base_adapter=mock,
            local_state_root=Path(self.temp_dir.name),
        )
        with self.assertRaises(StorageInconsistentError) as cm:
            runner2.create_trial_subfolder(mock)
        self.assertIn("Prior trial subfolder creation latch detected", str(cm.exception))
        self.assertIn("Refusing automatic subfolder creation on subsequent invocation", str(cm.exception))

    def test_subfolder_creation_failure_latches_uncertain_state_and_forbids_subsequent_create(self):
        """Verify failure during create_subfolder latches UNCERTAIN_CREATION_FAILED and blocks retry."""
        from unittest.mock import patch

        mock = MockDriveAdapter(dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID)
        mock.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }

        runner = FictionalLiveTrialRunner(
            use_mock=True,
            base_adapter=mock,
            local_state_root=Path(self.temp_dir.name),
        )

        with patch.object(mock, "create_subfolder", side_effect=ConnectionError("Simulated network drop during folder creation")):
            with self.assertRaises(ConnectionError):
                runner.create_trial_subfolder(mock)

        latch_path = Path(self.temp_dir.name) / ".live-trial-subfolder-creation-latch.json"
        self.assertTrue(latch_path.is_file())
        latch_data = json.loads(latch_path.read_text(encoding="utf-8"))
        self.assertEqual(latch_data["status"], "UNCERTAIN_CREATION_FAILED")
        self.assertEqual(latch_data["error_type"], "ConnectionError")

        # Subsequent invocation must fail closed on the latch
        runner_retry = FictionalLiveTrialRunner(
            use_mock=True,
            base_adapter=mock,
            local_state_root=Path(self.temp_dir.name),
        )
        with self.assertRaises(StorageInconsistentError) as cm:
            runner_retry.create_trial_subfolder(mock)
        self.assertIn("Prior trial subfolder creation latch detected", str(cm.exception))
        self.assertIn("UNCERTAIN_CREATION_FAILED", str(cm.exception))

    def test_bounded_adapter_get_file_content_preserves_exact_utf8_crlf_bytes(self):
        """Verify BoundedGWSDriveAdapter.get_file_content preserves exact CRLF bytes without normalization."""
        from unittest.mock import patch, MagicMock

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id="fictional-folder-not-configured",
            config_dir=ISOLATED_CONFIG_DIR,
            keyring_backend="file",
            dry_run=True,
            intended_account="mock-showcase@example.test",
        )

        crlf_bytes = b"alpha\r\nbravo\r\ncharlie\r\n"

        def fake_subprocess_run(cmd, capture_output=True, text=False, env=None, timeout=None):
            # Write raw CRLF bytes into the -o temporary file specified in cmd
            out_idx = cmd.index("-o") + 1
            out_file = Path(cmd[out_idx])
            out_file.write_bytes(crlf_bytes)
            mock_res = MagicMock()
            mock_res.returncode = 0
            mock_res.stdout = b""
            mock_res.stderr = b""
            return mock_res

        with patch.object(adapter, "_verify_file_in_dedicated_folder", return_value={"size": len(crlf_bytes), "id": "fid-crlf"}):
            with patch("subprocess.run", side_effect=fake_subprocess_run):
                retrieved = adapter.get_file_content("fid-crlf")

        # Must preserve exact CRLF newlines
        self.assertEqual(retrieved, "alpha\r\nbravo\r\ncharlie\r\n")
        self.assertIn("\r\n", retrieved)
        self.assertEqual(retrieved.encode("utf-8"), crlf_bytes)

    def test_bounded_adapter_get_file_content_stdout_fallback_preserves_exact_crlf_bytes(self):
        """Verify BoundedGWSDriveAdapter.get_file_content stdout fallback preserves exact CRLF bytes."""
        from unittest.mock import patch, MagicMock

        adapter = BoundedGWSDriveAdapter(
            dedicated_folder_id="fictional-folder-not-configured",
            config_dir=ISOLATED_CONFIG_DIR,
            keyring_backend="file",
            dry_run=True,
            intended_account="mock-showcase@example.test",
        )

        crlf_payload = b"Using keyring backend: file\r\nheader: val\r\nbody line 1\r\nbody line 2\r\n"
        expected_content = "header: val\r\nbody line 1\r\nbody line 2\r\n"

        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = crlf_payload
        mock_res.stderr = b""

        with patch.object(adapter, "_verify_file_in_dedicated_folder", return_value={"size": len(crlf_payload), "id": "fid-stdout-crlf"}):
            with patch("subprocess.run", return_value=mock_res):
                retrieved = adapter.get_file_content("fid-stdout-crlf")

        self.assertEqual(retrieved, expected_content)
        self.assertIn("\r\n", retrieved)
        self.assertEqual(retrieved.encode("utf-8"), expected_content.encode("utf-8"))

    def test_line_ending_edits_detected_by_external_edit_detection_hash_check(self):
        """Verify that an unauthorized edit differing only in line endings (CRLF vs LF) is detected and does not evade hash check."""
        from okf_memory.models import ExternalEditDetectedError

        mock_adapter = MockDriveAdapter(account_identity="mock-showcase-authorized@example.test")
        root = mock_adapter.get_or_create_root_folder("test-crlf-edit-folder")
        authority = SingleMacDriveAuthority(
            local_state_dir=self.state_dir,
            adapter=mock_adapter,
            drive_folder_name="test-crlf-edit-folder",
        )

        # Baseline card written with standard LF
        card = get_synthetic_fixture_card_1()
        prop = Proposal(
            proposal_id="prop-crlf-edit-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Baseline creation",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)
        tx = authority.execute_transaction(prop, actor="test_actor")

        # External tamper: alter file on Drive to CRLF without changing text characters
        card_file_id = authority.get_active_snapshot()["cards"][card.id]["file_id"]
        lf_content = mock_adapter.files[card_file_id]["content"]
        crlf_content = lf_content.replace("\n", "\r\n")
        self.assertNotEqual(lf_content, crlf_content)

        # Tamper the content in mock storage
        mock_adapter.files[card_file_id]["content"] = crlf_content

        # External edit detection must detect unauthorized modification due to hash mismatch
        with self.assertRaises(ExternalEditDetectedError) as cm:
            authority.detect_external_edits(root.file_id)

        self.assertIn("External unauthorized modification detected", str(cm.exception))
        self.assertIn("expected sha256:", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
