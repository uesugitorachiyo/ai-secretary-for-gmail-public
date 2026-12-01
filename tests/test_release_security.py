"""Regression tests for release privacy and local storage boundaries."""
import json
import unicodedata
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from okf_memory.drive_adapter import BoundedGWSDriveAdapter
from okf_memory.gws_investigation import check_gws_auth_status
from okf_memory.live_secretary import validate_fictional_secretary_proposal
from okf_memory.models import (CardStatus, DrivePreconditionNotSupportedError,
                               MemoryCard, Proposal, SourceRef, SourceVerificationState,
                               StorageInconsistentError)
from okf_memory.storage import OKFStorage


class TestReleaseSecurity(unittest.TestCase):
    def test_japanese_text_stays_in_localization_data(self):
        root = Path(__file__).resolve().parents[1]
        code_extensions = {".py", ".gs", ".js", ".cjs", ".mjs", ".sh"}
        data_file = root / "apps-script" / "worker" / "JapaneseTranslations.gs"
        scripts = ("HIRAGANA", "KATAKANA", "HALFWIDTH KATAKANA",
                   "CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
        for directory in ("apps-script", "okf_memory", "tests", "fixtures", "tools"):
            for path in (root / directory).rglob("*"):
                if path.suffix not in code_extensions or path == data_file or not path.is_file():
                    continue
                with self.subTest(path=path.relative_to(root)):
                    characters = path.read_text(encoding="utf-8")
                    self.assertFalse(any(unicodedata.name(char, "").startswith(scripts) for char in characters))

    def test_pending_and_claim_ids_cannot_escape_state_directory(self):
        from okf_memory.authority import SingleMacDriveAuthority
        from okf_memory.drive_adapter import MockDriveAdapter
        with tempfile.TemporaryDirectory() as tmp:
            authority = SingleMacDriveAuthority(Path(tmp) / "state", MockDriveAdapter())
            victim = Path(tmp) / "victim.json"
            victim.write_text("preserve", encoding="utf-8")
            for unsafe in ("x/../../victim", "../victim", "x\\..\\victim", "", None):
                value = SimpleNamespace(pending_id=unsafe, to_dict=lambda: {})
                with self.subTest(unsafe=unsafe):
                    for action in (lambda: authority.save_pending_record(value),
                                   lambda: authority.save_decision_claim(value),
                                   lambda: authority.get_pending_record(unsafe),
                                   lambda: authority.get_decision_claim(unsafe),
                                   lambda: authority.delete_pending_record(unsafe)):
                        with self.assertRaises(StorageInconsistentError):
                            action()
            self.assertEqual(victim.read_text(), "preserve")

    def test_uncertain_secretary_latch_refuses_second_folder(self):
        from okf_memory.live_secretary import SecretaryLiveTrialRunner
        from okf_memory.drive_adapter import MockDriveAdapter
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = SecretaryLiveTrialRunner(use_mock=True, local_state_dir=root)
            adapter = MockDriveAdapter()
            latch = root / ".secretary-live-subfolder-creation-latch.json"
            for payload in ('{"status":"IN_PROGRESS"}', '{"status":"UNCERTAIN_CREATION_FAILED"}', 'not-json'):
                latch.write_text(payload)
                with patch.object(adapter, "create_subfolder") as create:
                    with self.assertRaises(StorageInconsistentError):
                        runner.create_dedicated_subfolder(adapter)
                    create.assert_not_called()

    def test_atomic_state_file_private_on_posix(self):
        import os
        from okf_memory.authority import _atomic_durable_write
        if os.name != "posix":
            self.skipTest("POSIX mode bits required")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "private.json"
            _atomic_durable_write(target, "{}")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_history_refuses_content_changed_after_hash_observation(self):
        import hashlib
        from okf_memory.drive_adapter import MockDriveAdapter
        from okf_memory.reconstruction import DriveMemoryReconstructor, ReconstructedCardInfo
        card = MemoryCard(id="okf-0001", title="Example", summary="Example", tags=[], status=CardStatus.ACTIVE, revision=1)
        info = ReconstructedCardInfo(card=card, file_id="fictional-file", filename="okf-0001.md",
            sha256=hashlib.sha256(b"first content").hexdigest(), is_hash_verified=True, has_commit_marker=True)
        adapter = MockDriveAdapter(dedicated_folder_id="fixture")
        reconstructor = DriveMemoryReconstructor(adapter)
        with patch.object(reconstructor, "reconstruct", return_value=SimpleNamespace(all_cards={card.id: info}, completeness="NO_ANOMALIES_OBSERVED_COMPLETENESS_UNKNOWN")), \
             patch.object(adapter, "get_file_content", return_value="changed content"):
            with self.assertRaises(StorageInconsistentError):
                reconstructor.get_card_history(card.id)

    def test_lock_owner_permission_denial_fails_closed(self):
        import os
        from okf_memory.engine import OKFEngine
        from okf_memory.models import ConcurrentWriterLockError
        with tempfile.TemporaryDirectory() as tmp:
            engine = OKFEngine(Path(tmp) / "store")
            engine.initialize()
            lock = engine.storage.lock_file
            lock.write_text(json.dumps({"pid": os.getpid() + 100000}))
            with patch("okf_memory.engine.os.kill", side_effect=PermissionError("not permitted")):
                with self.assertRaises(ConcurrentWriterLockError):
                    engine.recover_transaction()
            self.assertTrue(lock.exists())

    def test_legacy_phase3_runner_is_disabled(self):
        from okf_memory.phase3_live_trial import run_phase3_live_trial
        with self.assertRaises(StorageInconsistentError):
            run_phase3_live_trial()

    def test_untrusted_drive_pending_id_cannot_write_outside_state(self):
        from okf_memory.authority import SingleMacDriveAuthority
        from okf_memory.drive_adapter import MockDriveAdapter
        from okf_memory.secretary import AISecretary
        with tempfile.TemporaryDirectory() as tmp:
            authority = SingleMacDriveAuthority(Path(tmp) / "state", MockDriveAdapter())
            secretary = AISecretary(authority)
            outside = Path(tmp) / "victim.json"
            outside.write_text("preserve")
            card = {"id": "okf-0001", "status": "pending_resolution", "tags": ["pending:x/../../victim"]}
            with patch.object(authority, "get_active_snapshot", return_value={"cards": {"okf-0001": card}}), \
                 patch.object(authority, "read_card_with_provenance", return_value={"card": card}):
                with self.assertRaises(StorageInconsistentError):
                    secretary.reconcile_pending_records_from_storage()
            self.assertEqual(outside.read_text(), "preserve")

    def test_live_secretary_checks_account_before_folder_mutation(self):
        from okf_memory.live_secretary import SecretaryLiveTrialRunner
        from okf_memory.live_trial import FictionalLiveTrialRunner
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("fictional-folder", config_dir=tmp)
            runner = SecretaryLiveTrialRunner.__new__(SecretaryLiveTrialRunner)
            runner.local_state_dir = Path(tmp)
            runner.config_dir = tmp
            runner.authorized_account = "fictional@example.test"
            with patch.object(FictionalLiveTrialRunner, "validate_base_adapter_authorization", side_effect=DrivePreconditionNotSupportedError("unverified")), \
                 patch.object(adapter, "create_subfolder") as create:
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    runner.create_dedicated_subfolder(adapter, confirm_showcase_authorization=True)
                create.assert_not_called()
                self.assertFalse((Path(tmp) / ".secretary-live-subfolder-creation-latch.json").exists())

    def test_missing_recovery_backup_preserves_journal_and_new_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            new_card = store.cards_dir / "okf-0002.md"
            new_card.write_text("preserve")
            store.journal_file.write_text(json.dumps({"pre_existing_files": ["index.md"], "new_files": ["cards/okf-0002.md"]}))
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertTrue(new_card.exists())
            self.assertTrue(store.journal_file.exists())

    def test_direct_drive_mutation_requires_verified_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("fictional-folder", config_dir=tmp)
            with patch("okf_memory.drive_adapter.subprocess.run") as run:
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    adapter._execute_gws_command(["gws", "drive", "files", "create"], is_mutation=True)
                run.assert_not_called()
            adapter.intended_account = "fixture@example.test"
            denied = SimpleNamespace(is_connected=False, account_verified=False, granted_scopes=[])
            with patch.object(adapter, "check_connection", return_value=denied), \
                 patch("okf_memory.drive_adapter.subprocess.run") as run:
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    adapter._execute_gws_command(["gws", "drive", "files", "delete"], is_mutation=True)
                run.assert_not_called()

    def test_latch_allows_only_one_concurrent_claimant(self):
        from concurrent.futures import ThreadPoolExecutor
        from okf_memory.live_trial import _create_exclusive_latch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trial-latch.json"
            def claim():
                try:
                    _create_exclusive_latch(path, {"status": "IN_PROGRESS"})
                    return "created"
                except StorageInconsistentError:
                    return "refused"
            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(executor.map(lambda _: claim(), range(2)))
            self.assertCountEqual(outcomes, ["created", "refused"])

    def test_latch_fsync_failure_keeps_latch_for_review(self):
        from okf_memory.live_trial import _create_exclusive_latch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trial-latch.json"
            with patch("okf_memory.live_trial.os.fsync", side_effect=OSError("synthetic failure")):
                with self.assertRaises(OSError):
                    _create_exclusive_latch(path, {"status": "IN_PROGRESS"})
            self.assertTrue(path.exists())
            with self.assertRaises(StorageInconsistentError):
                _create_exclusive_latch(path, {"status": "IN_PROGRESS"})

    def test_incomplete_journal_and_corrupt_lock_preserve_recovery_evidence(self):
        from okf_memory.engine import OKFEngine
        from okf_memory.models import ConcurrentWriterLockError
        with tempfile.TemporaryDirectory() as tmp:
            engine = OKFEngine(Path(tmp) / "store")
            engine.initialize()
            engine.storage.journal_file.write_text(json.dumps({"new_files": []}))
            with self.assertRaises(StorageInconsistentError):
                engine.storage.rollback_transaction()
            self.assertTrue(engine.storage.journal_file.exists())
            engine.storage.lock_file.write_text("not-json")
            with self.assertRaises(ConcurrentWriterLockError):
                engine.recover_transaction()
            self.assertTrue(engine.storage.lock_file.exists())
            self.assertTrue(engine.storage.journal_file.exists())

    def test_direct_trial_folder_creation_checks_authorization_first(self):
        from okf_memory.live_trial import FictionalLiveTrialRunner
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("fictional-folder", config_dir=tmp)
            runner = FictionalLiveTrialRunner.__new__(FictionalLiveTrialRunner)
            runner.local_state_root = Path(tmp)
            with patch.object(runner, "validate_base_adapter_authorization", side_effect=DrivePreconditionNotSupportedError("unverified")), \
                 patch.object(adapter, "create_subfolder") as create:
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    runner.create_trial_subfolder(adapter, confirm_showcase_authorization=True)
                create.assert_not_called()
                self.assertFalse((Path(tmp) / ".live-trial-subfolder-creation-latch.json").exists())

    def test_secretary_runner_default_state_uses_temporary_directory(self):
        from okf_memory.live_secretary import SecretaryLiveTrialRunner
        with tempfile.TemporaryDirectory() as tmp:
            with patch("okf_memory.live_secretary.tempfile.mkdtemp", return_value=tmp) as mkdtemp:
                runner = SecretaryLiveTrialRunner(use_mock=True)
            self.assertEqual(runner.local_state_dir, Path(tmp))
            mkdtemp.assert_called_once()

    def test_existing_or_unrecognized_journal_blocks_new_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            original = '{"status": "unexpected", "evidence": "keep"}'
            store.journal_file.write_text(original)
            self.assertIsNotNone(store.has_uncommitted_transaction())
            with self.assertRaises(StorageInconsistentError):
                store.begin_transaction("tx-next", "create", [], [])
            self.assertEqual(store.journal_file.read_text(), original)

    def test_history_with_missing_commit_marker_is_not_trusted(self):
        import hashlib
        from okf_memory.drive_adapter import MockDriveAdapter
        from okf_memory.reconstruction import DriveMemoryReconstructor, ReconstructedCardInfo
        card = MemoryCard(id="okf-0001", title="Example", summary="Example", tags=[], status=CardStatus.ACTIVE, revision=1)
        info = ReconstructedCardInfo(card=card, file_id="fixture", filename="okf-0001.md",
            sha256=hashlib.sha256(b"content").hexdigest(), is_hash_verified=True, has_commit_marker=False)
        adapter = MockDriveAdapter(dedicated_folder_id="fixture")
        reconstructor = DriveMemoryReconstructor(adapter)
        view = SimpleNamespace(all_cards={card.id: info}, completeness="PARTIAL_OR_INCONSISTENT")
        with patch.object(reconstructor, "reconstruct", return_value=view), patch.object(adapter, "get_file_content") as read:
            result = reconstructor.get_card_history(card.id)
        self.assertFalse(result["is_trustworthy"])
        self.assertIsNone(result["revisions"][0]["exact_content"])
        read.assert_not_called()

    def test_legacy_windows_journal_paths_are_normalized_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            card = store.cards_dir / "okf-0001.md"
            card.write_text("temporary")
            store.journal_file.write_text(json.dumps({"pre_existing_files": [], "backup_sha256": {}, "new_files": ["cards\\okf-0001.md"]}))
            self.assertTrue(store.rollback_transaction()["rolled_back"])
            self.assertFalse(card.exists())

    def test_dangling_recovery_journal_link_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            store.journal_file.symlink_to(Path(tmp) / "missing")
            self.assertIsNotNone(store.has_uncommitted_transaction())
            with self.assertRaises(StorageInconsistentError):
                store.begin_transaction("tx-next", "create", [], [])
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertTrue(store.journal_file.is_symlink())

    def test_directory_at_journal_path_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            store.journal_file.mkdir()
            self.assertIsNotNone(store.has_uncommitted_transaction())
            with self.assertRaises(StorageInconsistentError):
                store.begin_transaction("tx-next", "create", [], [])
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()

    def test_normal_transaction_refuses_history_and_backup_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            outside = Path(tmp) / "outside.txt"
            outside.write_text("preserve")
            (store.history_dir / "okf-0001-events.jsonl").symlink_to(outside)
            with self.assertRaises(StorageInconsistentError):
                store.history_path("okf-0001")
            store.backup_dir.mkdir()
            (store.backup_dir / "index.md").symlink_to(outside)
            with self.assertRaises(StorageInconsistentError):
                store.begin_transaction("tx-1", "create", [store.index_file], [])
            self.assertEqual(outside.read_text(), "preserve")
            self.assertFalse(store.journal_file.exists())

    def test_latch_created_during_lock_acquisition_blocks_transaction(self):
        from okf_memory.authority import SingleMacDriveAuthority
        from okf_memory.drive_adapter import MockDriveAdapter
        with tempfile.TemporaryDirectory() as tmp:
            authority = SingleMacDriveAuthority.__new__(SingleMacDriveAuthority)
            authority.adapter = MockDriveAdapter()
            authority._is_latched_indeterminate = False
            authority.latch_file = Path(tmp) / "latch"
            authority.journal_file = Path(tmp) / "journal"
            authority.lock = MagicMock()
            authority.lock.acquire_exclusive.side_effect = lambda **kwargs: authority.latch_file.write_text("uncertain")
            authority.drive_folder_name = "fixture"
            with patch.object(authority.adapter, "get_or_create_root_folder") as root:
                with self.assertRaises(StorageInconsistentError):
                    authority._execute_transaction_under_lock(None)
                root.assert_not_called()
                authority.lock.release.assert_called_once()

    def test_pending_recovery_never_resolves_a_still_pending_card(self):
        from okf_memory.models import ClaimStatus, PendingStatus
        from okf_memory.secretary import AISecretary
        from okf_memory.drive_adapter import MockDriveAdapter
        claim = SimpleNamespace(status=ClaimStatus.CLAIMED, pending_id="pend-1", target_card_id="okf-1",
            expected_successor_card_id="okf-2", successor_card_id=None, expected_revision=1,
            claim_id="claim-1", caller_provenance={}, evidence="fixture", request_id="req-1", tx_id=None)
        record = SimpleNamespace(status=PendingStatus.PENDING, pending_id="pend-1", active_claim_id="claim-1", pending_card_id="okf-3")
        cards = {"okf-1": {"status": "superseded", "superseded_by": "okf-2"},
                 "okf-2": {"status": "active", "supersedes": "okf-1", "revision": 2},
                 "okf-3": {"status": "pending_resolution"}}
        authority = SimpleNamespace(adapter=MockDriveAdapter(), pending_lock=MagicMock(),
            list_decision_claims=MagicMock(return_value=[claim]), get_pending_record=MagicMock(return_value=record),
            get_decision_claim=MagicMock(return_value=claim), get_active_snapshot=MagicMock(return_value={"cards": cards}),
            read_card_with_provenance=MagicMock(return_value={"card": {"reason": "[claim:claim-1]"}}),
            save_decision_claim=MagicMock(), save_pending_record=MagicMock())
        secretary = AISecretary(authority)
        with patch.object(secretary, "reconcile_pending_records_from_storage", return_value=[]):
            result = secretary.recover_pending_decisions()
        self.assertEqual(result[0]["status"], "RECOVERY_VERIFICATION_FAILED")
        self.assertEqual(record.status, PendingStatus.PENDING)
        authority.save_decision_claim.assert_not_called()
        authority.save_pending_record.assert_not_called()

    def test_proposal_files_are_private_and_refuse_symlinks(self):
        import os
        from okf_memory.cli import _write_private_proposal
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proposal.json"
            _write_private_proposal(path, "{}")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            outside = Path(tmp) / "outside.json"
            outside.write_text("keep")
            link = Path(tmp) / "link.json"
            link.symlink_to(outside)
            with self.assertRaises(StorageInconsistentError):
                _write_private_proposal(link, "overwrite")
            self.assertEqual(outside.read_text(), "keep")

    def test_dry_run_drops_untrusted_fields_and_error_details(self):
        from okf_memory.gws_investigation import run_gws_drive_dry_run
        data = {"method": "GET", "url": "https://www.googleapis.com/drive/v3/files?token=SYNTHETIC_SECRET_MARKER",
                "unexpected": "SYNTHETIC_SECRET_MARKER"}
        response = SimpleNamespace(stdout=json.dumps(data))
        with patch("okf_memory.gws_investigation.shutil.which", return_value="gws"), \
             patch("okf_memory.gws_investigation.subprocess.run", return_value=response):
            result = run_gws_drive_dry_run()
            self.assertTrue(result["dry_run_success"])
            self.assertNotIn("SYNTHETIC_SECRET_MARKER", repr(result))

    def test_live_trial_folder_creation_requires_explicit_confirmation(self):
        from okf_memory.live_trial import FictionalLiveTrialRunner
        from okf_memory.live_secretary import SecretaryLiveTrialRunner
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("fictional-folder", config_dir=tmp)
            for cls, method in ((FictionalLiveTrialRunner, "create_trial_subfolder"),
                                (SecretaryLiveTrialRunner, "create_dedicated_subfolder")):
                runner = cls.__new__(cls)
                with patch.object(adapter, "create_subfolder") as create:
                    with self.assertRaises(DrivePreconditionNotSupportedError):
                        getattr(runner, method)(adapter)
                    create.assert_not_called()

    def test_secretary_authority_rejects_wrong_parent_and_excess_quota(self):
        from okf_memory.live_secretary import BoundedSecretaryLiveAuthority, PARENT_DEDICATED_FOLDER_ID
        from okf_memory.drive_adapter import MockDriveAdapter
        with tempfile.TemporaryDirectory() as tmp:
            for parent, quota in (("wrong-parent", 1), (PARENT_DEDICATED_FOLDER_ID, 999)):
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    BoundedSecretaryLiveAuthority(tmp, MockDriveAdapter(), "sub", "fictional-trial-sec-a1b2c3", parent_folder_id=parent, max_transactions=quota)

    def test_recovery_aborts_if_fresh_lock_cannot_be_acquired(self):
        from okf_memory.engine import OKFEngine
        from okf_memory.models import ConcurrentWriterLockError
        with tempfile.TemporaryDirectory() as tmp:
            engine = OKFEngine(Path(tmp) / "store")
            engine.initialize()
            with patch.object(engine.storage, "acquire_lock", side_effect=ConcurrentWriterLockError("busy")), \
                 patch.object(engine.storage, "rollback_transaction") as rollback:
                with self.assertRaises(ConcurrentWriterLockError):
                    engine.recover_transaction()
                rollback.assert_not_called()

    def test_untrusted_scope_diagnostics_do_not_echo_sensitive_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("fictional", config_dir=tmp)
            with patch.object(adapter, "_execute_gws_command", return_value={"token_valid": True, "scopes": ["SYNTHETIC_SECRET_MARKER"]}):
                status = adapter.check_connection()
            self.assertFalse(status.is_connected)
            self.assertNotIn("SYNTHETIC_SECRET_MARKER", repr(status))

    def test_trial_quota_serializes_parallel_calls_on_same_instance(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from okf_memory.authority import SingleMacDriveAuthority
        from okf_memory.live_trial import BoundedLiveTrialAuthority
        from okf_memory.live_secretary import BoundedSecretaryLiveAuthority
        with tempfile.TemporaryDirectory() as tmp:
            for cls, validator in ((BoundedLiveTrialAuthority, "okf_memory.live_trial.validate_synthetic_trial_proposal"),
                                   (BoundedSecretaryLiveAuthority, "okf_memory.live_secretary.validate_fictional_secretary_proposal")):
                authority = cls.__new__(cls)
                authority._trial_mutex = threading.RLock()
                authority._trial_tx_count = 0
                authority._is_latched_indeterminate = False
                authority.latch_file = Path(tmp) / "absent"
                authority.trial_context = SimpleNamespace(max_transactions=1)
                authority.max_transactions = 1
                def submit(_):
                    try:
                        authority._execute_transaction_under_lock(None)
                        return "committed"
                    except DrivePreconditionNotSupportedError:
                        return "refused"
                with patch.object(authority, "_validate_trial_preconditions"), patch(validator), \
                     patch.object(SingleMacDriveAuthority, "_execute_transaction_under_lock", return_value={}):
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        outcomes = list(executor.map(submit, range(2)))
                self.assertCountEqual(outcomes, ["committed", "refused"])
                self.assertEqual(authority._trial_tx_count, 1)

    def test_preliminary_auth_serialization_hides_unknown_fields(self):
        from okf_memory.auth_verifier import VerifiedTokenContext
        secret = "SYNTHETIC_SECRET_MARKER"
        ctx = VerifiedTokenContext(is_verified=False, account_identity=None, granted_scopes=[secret],
            credential_source=secret, auth_method=secret, token_valid=False, verified_at="fixture",
            diagnostic_message=secret, error_reason="scope_deficit")
        self.assertNotIn(secret, repr(ctx.to_dict()))

    def test_concurrent_recoveries_do_not_share_the_writer_lock(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from okf_memory.engine import OKFEngine, fcntl
        from okf_memory.models import ConcurrentWriterLockError
        if fcntl is None:
            self.skipTest("POSIX advisory locks required")
        with tempfile.TemporaryDirectory() as tmp:
            engine = OKFEngine(Path(tmp) / "store")
            engine.initialize()
            entered, release = threading.Event(), threading.Event()
            def rollback():
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test synchronization failed")
                return {"rolled_back": True}
            with patch.object(engine.storage, "rollback_transaction", side_effect=rollback):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(engine.recover_transaction)
                    self.assertTrue(entered.wait(3))
                    try:
                        with self.assertRaises(ConcurrentWriterLockError):
                            engine.recover_transaction()
                    finally:
                        release.set()
                    self.assertTrue(first.result()["rolled_back"])

    def test_recovered_receipt_distinguishes_predecessor_and_pending_archives(self):
        from okf_memory.models import ClaimStatus, PendingStatus
        from okf_memory.secretary import AISecretary
        from okf_memory.drive_adapter import MockDriveAdapter
        claim = SimpleNamespace(status=ClaimStatus.CLAIMED, pending_id="pend-1", target_card_id="okf-1",
            expected_successor_card_id="okf-2", successor_card_id=None, expected_revision=1, committed_at=None,
            claim_id="claim-1", caller_provenance={}, evidence="fixture", request_id="req-1", tx_id=None)
        record = SimpleNamespace(status=PendingStatus.PENDING, pending_id="pend-1", active_claim_id="claim-1", pending_card_id="okf-3")
        cards = {"okf-1": {"status": "superseded", "superseded_by": "okf-2"},
                 "okf-2": {"status": "active", "supersedes": "okf-1", "revision": 2},
                 "okf-3": {"status": "resolved", "revision": 2, "resolved_to": "okf-2", "resolved_target": "okf-1"}}
        history = {"pred-archive": {"card_id": "okf-1", "revision": 1, "sha256": "pred-hash"},
                   "pending-archive": {"card_id": "okf-3", "revision": 1, "sha256": "pending-hash"}}
        def read(card_id):
            if card_id == "okf-2":
                return {"card": {"reason": "[claim:claim-1]"}}
            return {"card": {"tags": ["pending:pend-1", "resolved_to:okf-2", "resolved_target:okf-1"]}}
        authority = SimpleNamespace(adapter=MockDriveAdapter(), get_decision_claim=MagicMock(return_value=claim),
            read_card_with_provenance=MagicMock(side_effect=read), save_decision_claim=MagicMock(), save_pending_record=MagicMock())
        receipt = AISecretary(authority)._reconcile_committed_decision_claim(record, {"cards": cards, "history_revisions": history, "tx_id": "unrelated-later-tx"})
        self.assertEqual(receipt.history_filename, "pred-archive")
        self.assertEqual(receipt.history_archive_hash, "pred-hash")
        self.assertEqual(receipt.pending_archive_filename, "pending-archive")
        self.assertEqual(receipt.pending_archive_hash, "pending-hash")
        self.assertEqual(receipt.tx_id, "unknown-unverified")

    def test_general_adapter_status_does_not_emit_untrusted_verifier_fields(self):
        from okf_memory.auth_verifier import VerifiedTokenContext
        from okf_memory.drive_adapter import GWSDriveAdapter
        secret = "SYNTHETIC_SECRET_MARKER"
        token = VerifiedTokenContext(is_verified=False, account_identity=None, granted_scopes=[secret],
            credential_source=secret, auth_method=secret, token_valid=False, verified_at="fixture",
            diagnostic_message=secret, error_reason="scope_deficit")
        verifier = MagicMock()
        verifier.verify.return_value = token
        with patch("okf_memory.drive_adapter.check_gws_installed", return_value={"installed": True, "binary_path": "gws"}):
            adapter = GWSDriveAdapter(verifier=verifier)
        self.assertNotIn(secret, repr(adapter.check_connection().to_dict()))

    def test_empty_symlinked_cards_directory_is_not_reported_as_empty_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            outside = Path(tmp) / "external-empty"
            outside.mkdir()
            store.cards_dir.rmdir()
            store.cards_dir.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(StorageInconsistentError):
                store.scan_cards()

    def test_corrupt_or_legacy_unhashed_backup_is_not_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            original = store.index_file.read_text()
            store.begin_transaction("tx-fixture", "create", [store.index_file], [])
            backup = store.backup_dir / "index.md"
            backup.write_text("tampered")
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertEqual(store.index_file.read_text(), original)
            self.assertTrue(store.journal_file.exists())
            journal = json.loads(store.journal_file.read_text())
            journal.pop("backup_sha256")
            store.journal_file.write_text(json.dumps(journal))
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertTrue(store.journal_file.exists())

    def test_backup_fsync_failure_does_not_publish_transaction_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            original = store.index_file.read_text()
            with patch("okf_memory.storage.os.fsync", side_effect=OSError("synthetic sync failure")):
                with self.assertRaises(OSError):
                    store.begin_transaction("tx-fixture", "create", [store.index_file], [])
            self.assertFalse(store.journal_file.exists())
            self.assertEqual(store.index_file.read_text(), original)

    def test_unhashed_empty_legacy_journal_is_not_automatically_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            card = store.cards_dir / "okf-0001.md"
            card.write_text("preserve")
            store.journal_file.write_text(json.dumps({"pre_existing_files": [], "new_files": ["cards/okf-0001.md"]}))
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertTrue(card.exists())
            self.assertTrue(store.journal_file.exists())

    def test_card_paths_reject_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            for value in ("../outside", "a/../../outside", "/tmp/outside", "a\\b", "", None):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        store.card_path(value)
                    with self.assertRaises(ValueError):
                        store.history_path(value)
            self.assertEqual(store.card_path("okf-0001"), store.cards_dir / "okf-0001.md")

    def test_recovery_validates_all_paths_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            valid = store.cards_dir / "okf-0001.md"
            valid.write_text("keep", encoding="utf-8")
            outside = Path(tmp) / "outside.md"
            outside.write_text("keep", encoding="utf-8")
            store.journal_file.write_text(json.dumps({"new_files": ["cards/okf-0001.md", "../outside.md"]}))
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertTrue(valid.exists())
            self.assertEqual(outside.read_text(), "keep")
            self.assertTrue(store.journal_file.exists())

    def test_recovery_rejects_symlink_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OKFStorage(Path(tmp) / "store")
            store.initialize()
            outside = Path(tmp) / "outside.md"
            outside.write_text("keep")
            (store.cards_dir / "okf-0001.md").symlink_to(outside)
            store.journal_file.write_text(json.dumps({"new_files": ["cards/okf-0001.md"]}))
            with self.assertRaises(StorageInconsistentError):
                store.rollback_transaction()
            self.assertEqual(outside.read_text(), "keep")

    def test_auth_status_omits_unexpected_sensitive_fields(self):
        fake = SimpleNamespace(stdout=json.dumps({"auth_method": "SYNTHETIC_SECRET_MARKER", "storage": "SYNTHETIC_SECRET_MARKER", "secret": "SYNTHETIC_SECRET_MARKER"}))
        with patch("okf_memory.gws_investigation.shutil.which", return_value="gws"), patch(
            "okf_memory.gws_investigation.subprocess.run", return_value=fake
        ):
            self.assertNotIn("SYNTHETIC_SECRET_MARKER", repr(check_gws_auth_status()))

    def test_auth_error_fields_are_not_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "client_secret.json").write_text("{}")
            adapter = BoundedGWSDriveAdapter("synthetic-folder", config_dir=tmp)
            for data in ({"encryption_valid": False, "encryption_error": "SYNTHETIC_SECRET_MARKER"},
                         {"token_valid": False, "token_error": "SYNTHETIC_SECRET_MARKER"}):
                with patch.object(adapter, "_execute_gws_command", return_value=data):
                    self.assertNotIn("SYNTHETIC_SECRET_MARKER", repr(adapter.check_connection()))
            response = SimpleNamespace(returncode=0, stdout=json.dumps({"error": {"message": "SYNTHETIC_SECRET_MARKER"}}), stderr="")
            with patch("okf_memory.drive_adapter.subprocess.run", return_value=response):
                with self.assertRaises(StorageInconsistentError) as cm:
                    adapter._execute_gws_command(["gws", "auth", "status"])
                self.assertNotIn("SYNTHETIC_SECRET_MARKER", str(cm.exception))

    def test_fictional_sender_requires_reserved_terminal_domain(self):
        for origin in ("person@fiction.test.evil.invalid", "person@example.test.evil.invalid"):
            card = MemoryCard(id="okf-0001", title="Example", summary="Example", tags=[], status=CardStatus.ACTIVE,
                source_refs=[SourceRef(ref_id="msg-1", source_type="gmail_message", origin=origin,
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED)], revision=1)
            proposal = Proposal(proposal_id="prop-test-01", action_type="create", target_card_id=None,
                                proposed_card=card, reason="Synthetic test")
            proposal.approve_as_routine_ai(agent_name="ai_secretary_test", statement="Synthetic approval")
            with self.subTest(origin=origin):
                with self.assertRaises(DrivePreconditionNotSupportedError):
                    validate_fictional_secretary_proposal(proposal)
