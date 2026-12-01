"""Tests for approval provenance verification in OKF Memory.

Verifies:
1. Commit gate strictly rejects self-declared human authorization or unkeyed approval for writes.
2. New transactions preserve explicit approval classification ('simulated_test_approval')
   as self-reported and unverified (is_verified_approval=False, is_verified_human_authorization=False).
3. Old/legacy records missing approval classification return 'unknown'.
4. Absent, inconsistent, or contradictory approval metadata returns 'unknown' with warnings.
5. Strict boolean classification is enforced on is_simulated; absent legacy values do not default to True.
6. Tampered or corrupted event logs fail closed.
7. Unmatched event records (wrong card_id or revision) are never used as fallbacks and return 'unknown'.
8. Unbound card hashes, forged tx_ids, or invalid digest formats return 'unknown'.
9. Superseding never overwrites old unknown approval with the successor approval.
10. Commit marker forgery (unbound to snapshot history) returns 'unknown' and omits untrusted raw content.
11. Source verification is kept strictly distinct from authorization verification.
12. Structural schema boundaries: operational receipts omit personal/transcript keys (key names alone do not establish semantic redaction of string values).
13. Commit marker read strictly refuses when an uncommitted transaction journal is active.
14. SingleMacDriveAuthority mutation is strictly restricted to exact concrete MockDriveAdapter type (rejecting subclasses and real adapters upfront).
15. Read access is preserved for bounded adapters.
16. read_commit_marker strictly rejects orphan snapshots on disk as evidence.
17. read_commit_marker fails closed with StorageInconsistentError on any corrupted or broken active snapshot chain.
18. read_commit_marker detects mutable marker tampering, never labels authenticated, and explicitly reports marker integrity unknown.
19. read_commit_marker never echoes raw marker content, unvalidated free-text, or unexpected fields.
20. read_commit_marker strictly validates tx_id against exact ^tx-[0-9a-f]{8}$ regex before any path or network calls.
21. read_commit_marker never echoes attacker-controlled emails, multiline strings, or unexpected key names anywhere in serialized output or errors.
22. read_commit_marker exceptions report generic bounded categories only, never leaking malformed payloads or emails.
"""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from okf_memory.models import (
    CardStatus,
    MemoryCard,
    Proposal,
    SourceRef,
    SourceVerificationState,
    ExternalEditDetectedError,
    StorageInconsistentError,
    UnapprovedWriteError,
    DrivePreconditionNotSupportedError,
)
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import (
    MockDriveAdapter,
    BoundedGWSDriveAdapter,
    DriveConnectionStatus,
    DriveFileInfo,
)


class TestApprovalProvenance(unittest.TestCase):
    """Focused test suite for approval provenance tracking and verification."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.local_state = Path(self.td.name) / "authority_state"
        self.mock = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.local_state,
            adapter=self.mock,
            drive_folder_name="OKF-Memory",
        )

    def tearDown(self):
        self.td.cleanup()

    def _create_base_card(self, card_id="okf-0001", verified_sources=True):
        source_refs = []
        verified_at = None
        if verified_sources:
            source_refs = [
                SourceRef(
                    ref_id="src-v1",
                    source_type="fictional_spec",
                    date="2026-11-10",
                    origin="test_runner",
                    verification_state=SourceVerificationState.VERIFIED,
                )
            ]
            verified_at = "2026-11-10T12:00:00Z"
        return MemoryCard(
            id=card_id,
            title="Test Decision Card",
            summary="A test decision for approval provenance validation.",
            tags=["test", "provenance"],
            status=CardStatus.ACTIVE,
            verified_at=verified_at,
            source_refs=source_refs,
            body_markdown="Content under provenance test.",
        )

    def test_commit_gate_rejects_unkeyed_human_approval_for_writes(self):
        """Commit gate strictly blocks writes proposing unkeyed or self-declared human authorization."""
        card = self._create_base_card("okf-human-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-human-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Purported human authorization",
        )
        prop.approve(approver="alice@example.com", statement="I approve this.", is_simulated=False)

        # 1. Proposal model classifies unkeyed human claim as unknown
        self.assertEqual(prop.get_approval_classification(), "unknown")

        # 2. Commit gate strictly rejects execution
        with self.assertRaises(UnapprovedWriteError) as cm:
            self.authority.execute_transaction(prop)
        self.assertIn("Self-declared human approval or unkeyed claims are strictly prohibited", str(cm.exception))

    def test_commit_gate_rejects_missing_or_malformed_boolean_is_simulated(self):
        """Commit gate rejects proposals where is_simulated is not a strict boolean True."""
        card = self._create_base_card("okf-malform-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-mf-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Malformed simulation test",
        )
        prop.approve("simulated_reviewer")
        # Tamper approval record with non-boolean
        prop.approval_record.is_simulated = "true"  # String instead of bool!
        self.assertEqual(prop.get_approval_classification(), "unknown")

        with self.assertRaises(UnapprovedWriteError) as cm:
            self.authority.execute_transaction(prop)
        self.assertIn("approval classification 'unknown'", str(cm.exception))

    def test_new_transaction_preserves_simulated_approval_as_self_reported(self):
        """New transactions record simulated_test_approval as self-reported and unverified."""
        card = self._create_base_card("okf-0001", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-new-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Initial test card",
        )
        prop.approve(approver="simulated_reviewer", is_simulated=True)
        self.assertEqual(prop.get_approval_classification(), "simulated_test_approval")

        tx_res = self.authority.execute_transaction(prop, actor="test_agent")
        self.assertTrue(tx_res["success"])
        tx_id = tx_res["tx_id"]

        # 1. Verify Drive commit marker
        marker_data = self.authority.read_commit_marker(tx_id)
        self.assertEqual(marker_data["tx_id"], tx_id)
        self.assertEqual(marker_data["status"], "COMMITTED")
        self.assertEqual(marker_data["approval_classification"], "simulated_test_approval")
        self.assertTrue(marker_data["is_simulated"])
        self.assertFalse(marker_data["is_verified_approval"])
        self.assertFalse(marker_data["is_verified_human_authorization"])
        self.assertEqual(marker_data["approval_status"], "self_reported_simulation")
        self.assertTrue(any("self-reported simulation metadata" in w for w in marker_data["warnings"]))

        # 2. Verify read_card_with_provenance
        read_res = self.authority.read_card_with_provenance("okf-0001")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "simulated_test_approval")
        self.assertTrue(appr_prov["is_simulated"])
        self.assertFalse(appr_prov["is_verified_approval"])  # Unkeyed simulation CANNOT verify consent!
        self.assertFalse(appr_prov["is_verified_human_authorization"])
        self.assertEqual(appr_prov["status"], "self_reported_simulation")
        self.assertEqual(appr_prov["actor"], "test_agent")
        self.assertEqual(appr_prov["action"], "create")
        self.assertTrue(appr_prov["digest"].startswith("sha256:"))
        self.assertIn("self-reported and unverified", appr_prov["disclaimer"])

        # Source verification is distinct from authorization
        self.assertTrue(read_res["is_presented_as_verified"])  # Source docs verified
        self.assertFalse(read_res["is_verified_authorization"])  # Authorization is unkeyed simulation, NOT verified!

        # 3. Verify event log on Drive directly
        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-0001-events.jsonl")
        self.assertIsNotNone(ev_file)
        ev_content = self.mock.get_file_content(ev_file.file_id)
        ev_entry = json.loads(ev_content.strip())
        self.assertEqual(ev_entry["approval_classification"], "simulated_test_approval")
        self.assertTrue(ev_entry["is_simulated"])
        self.assertEqual(ev_entry["card_id"], "okf-0001")
        self.assertEqual(ev_entry["tx_id"], tx_id)

        # 4. Verify search results reflect approval provenance
        s_res = self.authority.search("provenance")
        self.assertEqual(s_res["total_matches"], 1)
        match = s_res["active_matches"][0]
        self.assertEqual(match["approval_classification"], "simulated_test_approval")
        self.assertTrue(match["is_simulated_approval"])
        self.assertTrue(match["is_presented_as_verified"])
        self.assertFalse(match["is_verified_authorization"])

    def test_marker_forgery_unbound_to_snapshot_returns_unknown(self):
        """A forged or orphaned commit marker on Drive not bound to local snapshot history returns unknown and omits untrusted raw content."""
        root = self.mock.get_or_create_root_folder("OKF-Memory")
        forged_tx_id = "tx-f0099001"
        forged_data = {
            "tx_id": forged_tx_id,
            "status": "COMMITTED",
            "card_id": "okf-fake",
            "approval_classification": "simulated_test_approval",
            "is_simulated": True,
            "committed_at": "2026-11-10T12:00:00Z",
        }
        self.mock.create_file(
            f"committed-tx-{forged_tx_id}.json",
            json.dumps(forged_data, indent=2),
            parent_id=root.file_id,
            mime_type="application/json",
        )

        marker_data = self.authority.read_commit_marker(forged_tx_id)
        self.assertEqual(marker_data["status"], "unknown")
        self.assertEqual(marker_data["approval_classification"], "unknown")
        self.assertEqual(marker_data["approval_status"], "unbound_or_forged_marker")
        self.assertFalse(marker_data["is_verified_approval"])
        self.assertFalse(marker_data["is_simulated"])
        self.assertIsNone(marker_data["card_id"])
        self.assertIsNone(marker_data["predecessor_id"])
        self.assertIsNone(marker_data["committed_at"])
        self.assertIsNone(marker_data["raw_marker"])
        self.assertTrue(any("unbound or forged marker" in w for w in marker_data["warnings"]))

    def test_unmatched_event_record_never_used_and_classified_as_unknown(self):
        """Adversarial / corrupted log: Events for different card or revision are NEVER used as fallback."""
        card = self._create_base_card("okf-unmatch-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-um-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Unmatched event test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-unmatch-01-events.jsonl")

        # Overwrite event log with events that match only a DIFFERENT card
        unmatched_ev = json.dumps({
            "card_id": "different-card-id",
            "revision": 99,
            "action": "create",
            "actor": "attacker",
            "digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            "approval_classification": "simulated_test_approval",
            "is_simulated": True,
            "timestamp": "2026-11-10T12:00:00Z",
        }) + "\n"
        unmatched_hash = hashlib.sha256(unmatched_ev.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, unmatched_ev)

        # Update snapshot hash so detect_external_edits passes
        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-unmatch-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": unmatched_hash,
        }
        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-unmatched-sim",
        )

        read_res = self.authority.read_card_with_provenance("okf-unmatch-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "unbound_event")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertFalse(appr_prov["is_verified_human_authorization"])
        self.assertTrue(any("No matching authoring event record found" in w for w in read_res["warnings"]))

    def test_unbound_card_hash_in_event_classified_as_unknown(self):
        """Event recording mismatched sha256 for card content is classified as unknown."""
        card = self._create_base_card("okf-badhash-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-bh-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Bad hash test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-badhash-01-events.jsonl")

        ev_entry = json.loads(self.mock.get_file_content(ev_file.file_id).strip())
        ev_entry["sha256"] = "deadbeef" * 8  # Forged/mismatched card hash!
        bad_hash_content = json.dumps(ev_entry) + "\n"
        bad_hash_digest = hashlib.sha256(bad_hash_content.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, bad_hash_content)

        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-badhash-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": bad_hash_digest,
        }
        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-badhash-sim",
        )

        read_res = self.authority.read_card_with_provenance("okf-badhash-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "unbound_card_hash")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertTrue(any("Event card hash mismatch" in w for w in read_res["warnings"]))

    def test_invalid_or_truncated_sha256_digest_classified_as_unknown(self):
        """Malformed or non-hex sha256 digest in event is classified as unknown."""
        card = self._create_base_card("okf-baddig-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-bd-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Bad digest test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-baddig-01-events.jsonl")

        ev_entry = json.loads(self.mock.get_file_content(ev_file.file_id).strip())
        ev_entry["digest"] = "sha256:not_a_valid_hex_string"  # Invalid digest!
        bad_dig_content = json.dumps(ev_entry) + "\n"
        bad_dig_hash = hashlib.sha256(bad_dig_content.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, bad_dig_content)

        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-baddig-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": bad_dig_hash,
        }
        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-baddig-sim",
        )

        read_res = self.authority.read_card_with_provenance("okf-baddig-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "invalid_digest")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertTrue(any("invalid or unbound digest format" in w for w in read_res["warnings"]))

    def test_legacy_record_missing_approval_classification_returns_unknown(self):
        """Historical cards missing approval classification return 'unknown' without failing or inventing approval."""
        card = self._create_base_card("okf-legacy-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-legacy-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Legacy card",
        )
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")

        # Simulate legacy event log: strip approval_classification and is_simulated
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-legacy-01-events.jsonl")
        ev_entry = json.loads(self.mock.get_file_content(ev_file.file_id).strip())
        ev_entry.pop("approval_classification", None)
        ev_entry.pop("is_simulated", None)
        legacy_ev_content = json.dumps(ev_entry) + "\n"
        legacy_ev_hash = hashlib.sha256(legacy_ev_content.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, legacy_ev_content)

        # Also simulate legacy commit marker missing approval_classification
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")
        marker_data = json.loads(self.mock.get_file_content(marker_file.file_id))
        marker_data.pop("approval_classification", None)
        marker_data.pop("is_simulated", None)
        self.mock.update_file(marker_file.file_id, json.dumps(marker_data, indent=2))

        # Advance immutable snapshot with updated legacy hashes
        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-legacy-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": legacy_ev_hash,
        }

        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-legacy-sim",
        )

        # 1. Read card provenance: classification must be 'unknown'
        read_res = self.authority.read_card_with_provenance("okf-legacy-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "unknown_legacy_record")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertFalse(appr_prov["is_verified_human_authorization"])
        self.assertFalse(read_res["is_verified_authorization"])
        self.assertTrue(any("unknown legacy record" in w for w in read_res["warnings"]))

        # 2. Read commit marker: classification must be 'unknown'
        read_marker = self.authority.read_commit_marker(tx_id)
        self.assertEqual(read_marker["approval_classification"], "unknown")
        self.assertFalse(read_marker["is_simulated"])
        self.assertFalse(read_marker["is_verified_approval"])
        self.assertTrue(any("unknown legacy record" in w for w in read_marker["warnings"]))

    def test_absent_event_log_returns_unknown(self):
        """When an event log is absent from Drive, read_card_with_provenance reports unknown with warnings."""
        card = self._create_base_card("okf-noev-01", verified_sources=True)
        root = self.mock.get_or_create_root_folder("OKF-Memory")
        card_raw = card.render_markdown()
        card_hash = hashlib.sha256(card_raw.encode("utf-8")).hexdigest()
        card_file = self.mock.create_file("okf-noev-01.md", card_raw, parent_id=root.file_id)

        # Create initial snapshot with only the card and NO event log
        self.authority.create_immutable_snapshot(
            sequence=1,
            cards={
                "okf-noev-01": {
                    "file_id": card_file.file_id,
                    "filename": "okf-noev-01.md",
                    "revision": 1,
                    "status": "active",
                    "sha256": card_hash,
                    "supersedes": None,
                    "superseded_by": None,
                }
            },
            drive_files={
                card_file.file_id: {"name": "okf-noev-01.md", "sha256": card_hash}
            },
            event_logs={},
            tx_id="tx-historical-init",
        )

        read_res = self.authority.read_card_with_provenance("okf-noev-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "absent")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertFalse(appr_prov["is_verified_human_authorization"])
        self.assertFalse(read_res["is_verified_authorization"])
        self.assertTrue(any("not found on Drive" in w for w in read_res["warnings"]))

    def test_contradictory_or_inconsistent_approval_metadata(self):
        """Inconsistent approval metadata (e.g. classification claims simulated but is_simulated=False) fails to unknown."""
        card = self._create_base_card("okf-inconsist-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-inc-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Inconsistent test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-inconsist-01-events.jsonl")

        # Inject contradictory metadata: classification says simulated, but is_simulated is False
        ev_entry = json.loads(self.mock.get_file_content(ev_file.file_id).strip())
        ev_entry["approval_classification"] = "simulated_test_approval"
        ev_entry["is_simulated"] = False  # Contradiction!
        new_ev_content = json.dumps(ev_entry) + "\n"
        new_ev_hash = hashlib.sha256(new_ev_content.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, new_ev_content)

        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-inconsist-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": new_ev_hash,
        }

        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-inconsistent-sim",
        )

        read_res = self.authority.read_card_with_provenance("okf-inconsist-01")
        appr_prov = read_res["approval_provenance"]
        self.assertEqual(appr_prov["classification"], "unknown")
        self.assertEqual(appr_prov["status"], "inconsistent_approval_metadata")
        self.assertFalse(appr_prov["is_verified_approval"])
        self.assertFalse(read_res["is_verified_authorization"])
        self.assertTrue(any("inconsistent approval metadata" in w for w in read_res["warnings"]))

    def test_tampered_event_log_fails_closed(self):
        """Tampered event log whose hash does not match snapshot fails closed with ExternalEditDetectedError."""
        card = self._create_base_card("okf-tamper-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-t-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Tamper test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-tamper-01-events.jsonl")

        # Modify event log on Drive without updating snapshot (simulating out-of-band edit)
        self.mock.update_file(ev_file.file_id, '{"card_id": "okf-tamper-01", "actor": "attacker"}\n')

        with self.assertRaises(ExternalEditDetectedError) as cm:
            self.authority.read_card_with_provenance("okf-tamper-01")
        self.assertTrue(
            "External modification detected on event log" in str(cm.exception)
            or "content hash mismatch" in str(cm.exception)
        )

    def test_corrupted_json_event_log_fails_closed(self):
        """Corrupted JSON line in event log fails closed with StorageInconsistentError."""
        card = self._create_base_card("okf-corrupt-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-c-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Corrupt JSON test",
        )
        prop.approve("simulated_reviewer")
        self.authority.execute_transaction(prop)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-corrupt-01-events.jsonl")

        corrupt_content = "NOT VALID JSON {malformed\n"
        corrupt_hash = hashlib.sha256(corrupt_content.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_file.file_id, corrupt_content)

        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-corrupt-01-events.jsonl"] = {
            "file_id": ev_file.file_id,
            "sha256": corrupt_hash,
        }

        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-corrupt-sim",
        )

        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_card_with_provenance("okf-corrupt-01")
        self.assertIn("malformed or corrupted JSON", str(cm.exception))

    def test_superseding_does_not_overwrite_old_unknown_approval(self):
        """Superseding a legacy/unknown card must NEVER overwrite its creation approval with successor's approval."""
        # 1. Create predecessor as a legacy card without approval metadata
        card_v1 = self._create_base_card("okf-legacy-pred", verified_sources=True)
        p1 = Proposal(
            proposal_id="p-sup-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card_v1,
            reason="Version 1",
        )
        p1.approve("simulated_reviewer")
        self.authority.execute_transaction(p1)

        root = self.mock.find_root_folder("OKF-Memory")
        ev_v1_file = self.authority.resolve_drive_file(root.file_id, "okf-legacy-pred-events.jsonl")
        ev1_entry = json.loads(self.mock.get_file_content(ev_v1_file.file_id).strip())
        ev1_entry.pop("approval_classification", None)
        ev1_entry.pop("is_simulated", None)
        legacy_ev1 = json.dumps(ev1_entry) + "\n"
        legacy_ev1_hash = hashlib.sha256(legacy_ev1.encode("utf-8")).hexdigest()
        self.mock.update_file(ev_v1_file.file_id, legacy_ev1)

        active_snap = self.authority.get_active_snapshot()
        new_event_logs = dict(active_snap["event_logs"])
        new_event_logs["okf-legacy-pred-events.jsonl"] = {
            "file_id": ev_v1_file.file_id,
            "sha256": legacy_ev1_hash,
        }
        self.authority.create_immutable_snapshot(
            sequence=active_snap["sequence"] + 1,
            cards=active_snap["cards"],
            drive_files=active_snap["drive_files"],
            event_logs=new_event_logs,
            parent_digest=active_snap.get("digest"),
            tx_id="tx-legacy-pred",
        )

        # Confirm predecessor starts with unknown legacy approval
        pre_read = self.authority.read_card_with_provenance("okf-legacy-pred")
        self.assertEqual(pre_read["approval_provenance"]["classification"], "unknown")
        self.assertEqual(pre_read["approval_provenance"]["status"], "unknown_legacy_record")

        # 2. Supersede with card v2 using simulated approval
        card_v2 = MemoryCard(
            id="okf-succ-02",
            title="Successor Decision Card",
            summary="Replacing legacy card.",
            tags=["test"],
            status=CardStatus.ACTIVE,
            verified_at="2026-11-10T14:00:00Z",
            supersedes="okf-legacy-pred",
            source_refs=[
                SourceRef(ref_id="s2", source_type="doc", date="2026-11-10", origin="test", verification_state=SourceVerificationState.VERIFIED)
            ],
            body_markdown="Successor body.",
        )
        p2 = Proposal(
            proposal_id="p-sup-02",
            action_type="supersede",
            target_card_id="okf-legacy-pred",
            expected_revision=1,
            proposed_card=card_v2,
            reason="Superseding with updated terms",
        )
        p2.approve("simulated_reviewer")
        tx2_res = self.authority.execute_transaction(p2)
        self.assertTrue(tx2_res["success"])

        # 3. Successor card has simulated approval
        read_v2 = self.authority.read_card_with_provenance("okf-succ-02")
        self.assertEqual(read_v2["status"], "active")
        self.assertEqual(read_v2["approval_provenance"]["classification"], "simulated_test_approval")

        # 4. CRITICAL: Predecessor card's creation approval MUST REMAIN UNKNOWN!
        # It must NOT be overwritten with successor's simulated approval!
        read_v1 = self.authority.read_card_with_provenance("okf-legacy-pred")
        self.assertEqual(read_v1["status"], "superseded")
        self.assertEqual(read_v1["approval_provenance"]["classification"], "unknown")
        self.assertEqual(read_v1["approval_provenance"]["status"], "unknown_legacy_record")
        # Predecessor separately records the supersession lifecycle event
        self.assertIn("supersession_provenance", read_v1["approval_provenance"])
        self.assertEqual(read_v1["approval_provenance"]["supersession_provenance"]["superseded_by"], "okf-succ-02")

    def test_source_verification_distinct_from_authorization(self):
        """Source verification and authorization verification remain strictly separate."""
        # 1. Card with verified sources but unkeyed simulated authorization
        c_ver_src = self._create_base_card("okf-srcver-01", verified_sources=True)
        p1 = Proposal(proposal_id="p-sv-01", action_type="create", target_card_id=None, proposed_card=c_ver_src, reason="test")
        p1.approve("simulated_reviewer")
        self.authority.execute_transaction(p1)

        read_res = self.authority.read_card_with_provenance("okf-srcver-01")
        # Source verification is True because source references are verified
        self.assertTrue(read_res["source_verification"]["is_verified"])
        self.assertTrue(read_res["is_presented_as_verified"])
        # Authorization is NOT verified: unkeyed simulation metadata cannot verify consent
        self.assertFalse(read_res["is_verified_authorization"])
        self.assertFalse(read_res["approval_provenance"]["is_verified_approval"])
        self.assertFalse(read_res["approval_provenance"]["is_verified_human_authorization"])

        # 2. Card with unverified sources
        c_unver_src = self._create_base_card("okf-srcunver-01", verified_sources=False)
        p2 = Proposal(proposal_id="p-sv-02", action_type="create", target_card_id=None, proposed_card=c_unver_src, reason="test")
        p2.approve("simulated_reviewer")
        self.authority.execute_transaction(p2)

        read_unver = self.authority.read_card_with_provenance("okf-srcunver-01")
        self.assertFalse(read_unver["source_verification"]["is_verified"])
        self.assertFalse(read_unver["is_presented_as_verified"])
        self.assertFalse(read_unver["is_verified_authorization"])

    def test_no_personal_data_or_transcripts_stored(self):
        """Verify schema boundaries: event logs and commit markers do not define personal data or transcript fields.

        Note: Schema key presence validates structural schema boundaries only; key names alone
        do NOT establish semantic redaction of string values or event authenticity.
        """
        card = self._create_base_card("okf-priv-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-priv-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Privacy boundary check",
        )
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop, actor="privacy_tester")
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")

        # 1. Inspect event log entry keys
        ev_file = self.authority.resolve_drive_file(root.file_id, "okf-priv-01-events.jsonl")
        ev_data = json.loads(self.mock.get_file_content(ev_file.file_id).strip())
        allowed_ev_keys = {
            "card_id",
            "tx_id",
            "actor",
            "action",
            "digest",
            "revision",
            "sha256",
            "approval_classification",
            "is_simulated",
            "timestamp",
        }
        self.assertTrue(set(ev_data.keys()).issubset(allowed_ev_keys))
        # Ensure forbidden fields are not present
        forbidden_keys = {"email", "user", "transcript", "messages", "tokens", "headers", "body"}
        self.assertFalse(any(k in ev_data for k in forbidden_keys))

        # 2. Inspect commit marker keys
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")
        marker_data = json.loads(self.mock.get_file_content(marker_file.file_id))
        allowed_marker_keys = {
            "tx_id",
            "status",
            "card_id",
            "predecessor_id",
            "approval_classification",
            "is_simulated",
            "committed_at",
            "recovered",
        }
        self.assertTrue(set(marker_data.keys()).issubset(allowed_marker_keys))
        self.assertFalse(any(k in marker_data for k in forbidden_keys))

    def test_read_commit_marker_refuses_active_journal(self):
        """read_commit_marker strictly refuses when an uncommitted transaction journal is active."""
        # 1. Commit a valid card first
        card = self._create_base_card("okf-jtest-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-jt-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Journal test",
        )
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        # Confirm reading works normally
        marker = self.authority.read_commit_marker(tx_id)
        self.assertEqual(marker["status"], "COMMITTED")

        # 2. Simulate active uncommitted transaction journal
        journal_file = self.local_state / ".active-transaction-journal.json"
        journal_file.write_text(json.dumps({"tx_id": "tx-active-incomplete"}), encoding="utf-8")

        # 3. read_commit_marker must raise StorageInconsistentError
        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_commit_marker(tx_id)
        self.assertIn("active uncommitted transaction journal present", str(cm.exception))

        # Cleanup journal
        journal_file.unlink()
        # Verify read works again after journal is removed
        marker_after = self.authority.read_commit_marker(tx_id)
        self.assertEqual(marker_after["status"], "COMMITTED")

    def test_mutation_restricted_to_mock_adapter_rejects_real_adapter_upfront(self):
        """execute_transaction strictly rejects BoundedGWSDriveAdapter and real adapters BEFORE any root creation, recovery, network or storage mutation."""
        from unittest.mock import MagicMock

        real_adapter = MagicMock(spec=BoundedGWSDriveAdapter)
        real_adapter.is_bounded_experimental = True
        real_adapter.is_mock = False
        real_adapter.dedicated_folder_id = "fictional-folder-not-configured"
        real_adapter.check_connection.return_value = DriveConnectionStatus(
            is_connected=True,
            auth_method="gws_cli_bounded_experimental",
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=False,
        )

        real_authority_state = self.local_state / "real_adapter_state"
        real_authority_state.mkdir(parents=True, exist_ok=True)
        real_authority = SingleMacDriveAuthority(
            local_state_dir=real_authority_state,
            adapter=real_adapter,
            drive_folder_name="OKF-Memory",
        )

        card = self._create_base_card("okf-real-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-real-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Real adapter test",
        )
        prop.approve("simulated_reviewer")

        # Attempt execute_transaction: must raise DrivePreconditionNotSupportedError
        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            real_authority.execute_transaction(prop)
        self.assertIn("SingleMacDriveAuthority write mutations are strictly restricted to the exact concrete", str(cm.exception))

        # CRITICAL: Verify NO root folder creation, NO file creation, NO network calls occurred
        real_adapter.get_or_create_root_folder.assert_not_called()
        real_adapter.create_file.assert_not_called()
        real_adapter.update_file.assert_not_called()
        real_adapter.delete_file.assert_not_called()
        real_adapter.list_files.assert_not_called()

    def test_mutation_rejects_mock_subclass_to_prevent_subclass_network_overrides(self):
        """execute_transaction strictly enforces exact concrete type check (type(adapter) is MockDriveAdapter).

        A subclass of MockDriveAdapter could override create_file/update_file to perform network writes;
        isinstance or duck-typing is therefore insufficient. The check must fail closed for any subclass.
        """
        class SubclassMockDriveAdapter(MockDriveAdapter):
            """Subclass that could hypothetically perform external or network writes."""
            def create_file(self, name, content, parent_id=None, mime_type="text/plain"):
                raise RuntimeError("Subclass override invoked!")

        subclass_adapter = SubclassMockDriveAdapter()
        subclass_state = self.local_state / "subclass_state"
        subclass_state.mkdir(parents=True, exist_ok=True)
        subclass_authority = SingleMacDriveAuthority(
            local_state_dir=subclass_state,
            adapter=subclass_adapter,
            drive_folder_name="OKF-Memory",
        )

        card = self._create_base_card("okf-subclass-01", verified_sources=True)
        prop = Proposal(
            proposal_id="prop-sc-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Subclass test",
        )
        prop.approve("simulated_reviewer")

        # isinstance(subclass_adapter, MockDriveAdapter) is True, but exact type check fails!
        self.assertTrue(isinstance(subclass_adapter, MockDriveAdapter))
        self.assertIsNot(type(subclass_adapter), MockDriveAdapter)

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            subclass_authority.execute_transaction(prop)
        self.assertIn("strictly restricted to the exact concrete in-memory MockDriveAdapter type", str(cm.exception))

    def test_read_access_preserved_for_bounded_adapter(self):
        """Read access and methods remain accessible and preserved on BoundedGWSDriveAdapter."""
        from unittest.mock import MagicMock

        real_adapter = MagicMock(spec=BoundedGWSDriveAdapter)
        real_adapter.is_bounded_experimental = True
        real_adapter.is_mock = False
        real_adapter.dedicated_folder_id = "fictional-folder-not-configured"
        real_adapter.check_connection.return_value = DriveConnectionStatus(
            is_connected=True,
            auth_method="gws_cli_bounded_experimental",
            account_identity=None,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=False,
        )

        # Setup mock behavior for read
        root_fi = DriveFileInfo(
            file_id="root-123",
            name="OKF-Memory",
            mime_type="application/vnd.google-apps.folder",
            etag="etag-root",
        )
        real_adapter.find_root_folder.return_value = root_fi
        real_adapter.list_files.return_value = []

        read_authority_state = self.local_state / "read_adapter_state"
        read_authority_state.mkdir(parents=True, exist_ok=True)
        read_authority = SingleMacDriveAuthority(
            local_state_dir=read_authority_state,
            adapter=real_adapter,
            drive_folder_name="OKF-Memory",
        )

        # Search should execute without mutation error
        s_res = read_authority.search("test")
        self.assertEqual(s_res["total_matches"], 0)
        real_adapter.find_root_folder.assert_called_with("OKF-Memory")

    def test_read_commit_marker_rejects_orphan_snapshot_as_evidence(self):
        """read_commit_marker strictly rejects orphan snapshots on disk not part of the active verified chain."""
        # 1. Genuine transaction 1 establishing verified active chain at sequence 1
        c1 = self._create_base_card("okf-legit-01", verified_sources=True)
        p1 = Proposal(proposal_id="p-legit-01", action_type="create", target_card_id=None, proposed_card=c1, reason="Legit")
        p1.approve("simulated_reviewer")
        self.authority.execute_transaction(p1)

        # 2. Inject an orphan snapshot file into snapshots directory (not referenced in active-snapshot.json or chain)
        orphan_snap_path = self.local_state / "snapshots" / "snapshot-9999-orphan001122.json"
        orphan_tx_id = "tx-0099ff88"
        orphan_snap_data = {
            "sequence": 9999,
            "tx_id": orphan_tx_id,
            "digest": "sha256:" + "0" * 64,
            "parent_digest": "sha256:" + "1" * 64,
            "cards": {"okf-orphan": {"id": "okf-orphan"}},
            "drive_files": {},
            "event_logs": {},
        }
        orphan_snap_path.write_text(json.dumps(orphan_snap_data), encoding="utf-8")

        # 3. Create a commit marker on Drive referencing this orphan tx_id
        root = self.mock.find_root_folder("OKF-Memory")
        marker_data = {
            "tx_id": orphan_tx_id,
            "status": "COMMITTED",
            "card_id": "okf-orphan",
            "approval_classification": "simulated_test_approval",
            "is_simulated": True,
            "committed_at": "2026-11-10T12:00:00Z",
        }
        self.mock.create_file(
            f"committed-tx-{orphan_tx_id}.json",
            json.dumps(marker_data),
            parent_id=root.file_id,
            mime_type="application/json",
        )

        # 4. read_commit_marker MUST REJECT the orphan snapshot as evidence and classify as unbound/unknown
        res = self.authority.read_commit_marker(orphan_tx_id)
        self.assertEqual(res["status"], "unknown")
        self.assertEqual(res["approval_status"], "unbound_or_forged_marker")
        self.assertEqual(res["approval_classification"], "unknown")
        self.assertFalse(res["is_simulated"])
        self.assertFalse(res["is_verified_approval"])
        self.assertIsNone(res["card_id"])
        self.assertIsNone(res["predecessor_id"])
        self.assertIsNone(res["raw_marker"])
        self.assertEqual(res["marker_integrity"], "unknown")
        self.assertTrue(any("lacks verified linkage to active snapshot chain" in w for w in res["warnings"]))

    def test_read_commit_marker_fails_closed_on_corrupt_active_chain(self):
        """read_commit_marker fails closed with StorageInconsistentError if any snapshot in the active chain is corrupted."""
        # 1. Commit card 1 (Sequence 1)
        c1 = self._create_base_card("okf-chain-01", verified_sources=True)
        p1 = Proposal(proposal_id="p-c1", action_type="create", target_card_id=None, proposed_card=c1, reason="Chain 1")
        p1.approve("simulated_reviewer")
        self.authority.execute_transaction(p1)

        # 2. Commit card 2 (Sequence 2)
        c2 = self._create_base_card("okf-chain-02", verified_sources=True)
        p2 = Proposal(proposal_id="p-c2", action_type="create", target_card_id=None, proposed_card=c2, reason="Chain 2")
        p2.approve("simulated_reviewer")
        tx2_res = self.authority.execute_transaction(p2)
        tx2_id = tx2_res["tx_id"]

        # Confirm read works before corruption
        self.assertEqual(self.authority.read_commit_marker(tx2_id)["status"], "COMMITTED")

        # 3. Corrupt parent snapshot (Sequence 1) on disk (chmod to writable first as snapshots are 0o400)
        seq1_files = list((self.local_state / "snapshots").glob("snapshot-0001-*.json"))
        self.assertTrue(len(seq1_files) == 1)
        import os
        os.chmod(seq1_files[0], 0o644)
        seq1_files[0].write_text("{CORRUPTED_NOT_VALID_JSON", encoding="utf-8")

        # 4. read_commit_marker must FAIL CLOSED with StorageInconsistentError
        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_commit_marker(tx2_id)
        self.assertIn("Corrupted parent snapshot", str(cm.exception))

    def test_read_commit_marker_mutable_changes_and_integrity_unknown(self):
        """read_commit_marker detects mutable marker tampering, never labels authenticated, and reports integrity unknown."""
        card = self._create_base_card("okf-mut-01", verified_sources=True)
        prop = Proposal(proposal_id="p-mut-01", action_type="create", target_card_id=None, proposed_card=card, reason="Mut test")
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")

        # 1. Genuine marker observation
        res1 = self.authority.read_commit_marker(tx_id)
        self.assertEqual(res1["status"], "COMMITTED")
        self.assertEqual(res1["card_id"], "okf-mut-01")
        self.assertEqual(res1["approval_classification"], "simulated_test_approval")
        self.assertTrue(res1["is_simulated"])
        self.assertFalse(res1["is_verified_approval"])
        self.assertFalse(res1["is_verified_human_authorization"])
        self.assertIsNone(res1["raw_marker"])  # NEVER echo raw marker
        self.assertEqual(res1["marker_integrity"], "unknown")  # No stored marker hash in snapshot
        self.assertTrue(any("Marker integrity is unknown" in w for w in res1["warnings"]))

        # 2. Tampering: external actor mutates card_id on Drive to a card not in the snapshot
        tampered_data = json.loads(self.mock.get_file_content(marker_file.file_id))
        tampered_data["card_id"] = "okf-hijacked"
        self.mock.update_file(marker_file.file_id, json.dumps(tampered_data))

        res_tampered = self.authority.read_commit_marker(tx_id)
        self.assertEqual(res_tampered["status"], "unknown")
        self.assertEqual(res_tampered["approval_status"], "unbound_or_forged_marker")
        self.assertIsNone(res_tampered["card_id"])
        self.assertIsNone(res_tampered["raw_marker"])
        self.assertEqual(res_tampered["marker_integrity"], "unknown")
        self.assertTrue(any("linkage broken" in w for w in res_tampered["warnings"]))

        # 3. Tampering: external actor mutates status to 'PENDING'
        tampered_data["status"] = "PENDING"
        self.mock.update_file(marker_file.file_id, json.dumps(tampered_data))
        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_commit_marker(tx_id)
        self.assertIn("invalid status", str(cm.exception))

    def test_read_commit_marker_never_echoes_unexpected_or_freetext_fields(self):
        """read_commit_marker never echoes raw marker content, unvalidated free-text, or unexpected fields."""
        card = self._create_base_card("okf-extra-01", verified_sources=True)
        prop = Proposal(proposal_id="p-ext-01", action_type="create", target_card_id=None, proposed_card=card, reason="Extra test")
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")

        # Inject unexpected fields and arbitrary free-text into commit marker
        injected_data = {
            "tx_id": tx_id,
            "status": "COMMITTED",
            "card_id": "okf-extra-01",
            "approval_classification": "simulated_test_approval",
            "is_simulated": True,
            "committed_at": "2026-11-10T12:00:00Z",
            "injected_script": "<script>alert('xss')</script>",
            "actor_email": "attacker@example.com",
            "free_text_statement": "The human owner definitely authorized this full transfer",
            "arbitrary_nested": {"key": "value", "trusted": True},
        }
        self.mock.update_file(marker_file.file_id, json.dumps(injected_data, indent=2))

        read_res = self.authority.read_commit_marker(tx_id)

        # 1. Observations are safely validated
        self.assertEqual(read_res["status"], "COMMITTED")
        self.assertEqual(read_res["card_id"], "okf-extra-01")
        self.assertEqual(read_res["approval_classification"], "simulated_test_approval")
        self.assertTrue(read_res["is_simulated"])
        self.assertFalse(read_res["is_verified_approval"])
        self.assertFalse(read_res["is_verified_human_authorization"])

        # 2. Raw marker content is strictly None (NEVER echoed)
        self.assertIsNone(read_res["raw_marker"])

        # 3. None of the unexpected or free-text fields are present in the response
        forbidden_injected = {"injected_script", "actor_email", "free_text_statement", "arbitrary_nested"}
        self.assertFalse(any(k in read_res for k in forbidden_injected))

        # 4. Warnings record the ignored unexpected fields
        self.assertTrue(any("unexpected unvalidated fields" in w for w in read_res["warnings"]))
        self.assertEqual(read_res["marker_integrity"], "unknown")

    def test_read_commit_marker_validates_tx_id_format_before_any_calls(self):
        """read_commit_marker strictly validates tx_id format against ^tx-[0-9a-f]{8}$ before any calls.

        Ensures emails, multiline strings, non-hex chars, or path traversal raise ValueError
        with generic message, never echoing the input or making adapter calls.
        """
        invalid_tx_ids = [
            "alice@example.com",
            "tx-12345678\nmultiline-injection",
            "tx-forged99",         # non-hex 'o', 'r', 'g'
            "../../etc/passwd",
            "tx-toolong123",
            "tx-short",
            "",
            "commit-12345678",
            "tx-1234567",          # 7 hex chars
            "tx-123456789",        # 9 hex chars
        ]

        from unittest.mock import MagicMock
        spy_adapter = MagicMock()

        for bad_id in invalid_tx_ids:
            with self.subTest(bad_id=bad_id):
                authority = SingleMacDriveAuthority(
                    local_state_dir=self.local_state,
                    adapter=spy_adapter,
                    drive_folder_name="OKF-Memory",
                )
                with self.assertRaises(ValueError) as cm:
                    authority.read_commit_marker(bad_id)
                self.assertEqual(
                    str(cm.exception),
                    "Invalid tx_id format: must match exact regex '^tx-[0-9a-f]{8}$'.",
                )
                # Verify input string was NOT echoed in error message
                if bad_id:
                    self.assertNotIn(bad_id, str(cm.exception))
                # Verify zero adapter calls were made
                spy_adapter.find_root_folder.assert_not_called()
                spy_adapter.list_files.assert_not_called()
                spy_adapter.get_file_content.assert_not_called()

    def test_read_commit_marker_never_echoes_emails_multilines_or_unexpected_keys_anywhere(self):
        """read_commit_marker never echoes attacker-controlled emails, multiline strings, or unexpected keys anywhere."""
        card = self._create_base_card("okf-san-01", verified_sources=True)
        prop = Proposal(proposal_id="p-san-01", action_type="create", target_card_id=None, proposed_card=card, reason="Sanitize test")
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")

        # Adversarial payload with emails, multiline strings, scripts, and unexpected keys
        adversarial_marker = {
            "tx_id": tx_id,
            "status": "COMMITTED",
            "card_id": "attacker.injected@evil-com.invalid\nmultiline_card",
            "predecessor_id": "supervisor.target@victim-org.invalid\nmultiline_pred",
            "approval_classification": "compromised.agent@internal-net.invalid\nmultiline_class",
            "is_simulated": True,
            "committed_at": "dan.admin@company-com.invalid\nmultiline_time",
            "recovered": False,
            # Unexpected keys containing emails, multiline strings, and scripts
            "user.email@domain-com.invalid": "email_as_key",
            "multiline\nkey\nheader": "multiline_key",
            "<script>alert(1)</script>": "script_key",
            "stolen_credentials": "bearer_token_abc123\nprivate_key_xyz",
        }
        self.mock.update_file(marker_file.file_id, json.dumps(adversarial_marker, indent=2))

        res = self.authority.read_commit_marker(tx_id)

        # 1. Full serialization check: neither json.dumps nor repr contains any injected strings
        serialized_json = json.dumps(res)
        serialized_repr = repr(res)

        injected_strings = [
            "attacker.injected@evil-com.invalid",
            "supervisor.target@victim-org.invalid",
            "compromised.agent@internal-net.invalid",
            "dan.admin@company-com.invalid",
            "user.email@domain-com.invalid",
            "multiline\nkey\nheader",
            "<script>",
            "stolen_credentials",
            "bearer_token_abc123",
            "private_key_xyz",
        ]

        for s in injected_strings:
            self.assertNotIn(s, serialized_json)
            self.assertNotIn(s, serialized_repr)

        # 2. Strict bounded observation verification
        self.assertEqual(res["status"], "unknown")
        self.assertEqual(res["approval_status"], "unbound_or_forged_marker")
        self.assertIsNone(res["card_id"])
        self.assertIsNone(res["predecessor_id"])
        self.assertIsNone(res["committed_at"])
        self.assertIsNone(res["raw_marker"])
        self.assertEqual(res["marker_integrity"], "unknown")
        self.assertFalse(res["is_verified_approval"])
        self.assertFalse(res["is_verified_human_authorization"])

        # 3. Warnings contain only generic bounded categories (count only, no key names or values)
        self.assertIn("Commit marker contains 4 unexpected unvalidated fields; ignored.", res["warnings"])
        self.assertIn("Commit marker specifies card_id not present in verified snapshot cards; linkage broken.", res["warnings"])

    def test_read_commit_marker_exceptions_never_leak_malformed_payload_or_emails(self):
        """read_commit_marker exception messages never leak malformed payload contents or emails."""
        card = self._create_base_card("okf-err-01", verified_sources=True)
        prop = Proposal(proposal_id="p-err-01", action_type="create", target_card_id=None, proposed_card=card, reason="Error test")
        prop.approve("simulated_reviewer")
        tx_res = self.authority.execute_transaction(prop)
        tx_id = tx_res["tx_id"]

        root = self.mock.find_root_folder("OKF-Memory")
        marker_file = self.authority.resolve_drive_file(root.file_id, f"committed-tx-{tx_id}.json")

        # 1. Malformed JSON with email and multiline payload
        self.mock.update_file(
            marker_file.file_id,
            "{'invalid_json': 'secret_leak@example.com\nmultiline_leak'}"
        )
        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_commit_marker(tx_id)
        self.assertEqual(str(cm.exception), "Commit marker on Drive contains malformed JSON.")
        self.assertNotIn("secret_leak@example.com", str(cm.exception))

        # 2. Status mismatch with email and multiline payload
        bad_status_payload = {
            "tx_id": tx_id,
            "status": "malicious_status@leak-com.invalid\nmultiline_status",
        }
        self.mock.update_file(marker_file.file_id, json.dumps(bad_status_payload))
        with self.assertRaises(StorageInconsistentError) as cm:
            self.authority.read_commit_marker(tx_id)
        self.assertEqual(str(cm.exception), "Commit marker on Drive has invalid status or tx_id mismatch.")
        self.assertNotIn("malicious_status@leak-com.invalid", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
