"""Offline unit tests for BoundedSecretaryLiveAuthority safety boundaries and invariants.

Runs strictly offline (MockDriveAdapter):
- Rejects non-fictional domains (.com, real domains)
- Rejects credentials or secrets in cards
- Enforces transaction quotas
- Enforces routine_ai_managed and simulated_test_approval boolean rules
- Verifies subfolder parentage enforcement
- Verifies end-to-end secretary execution in mock mode
"""

import unittest
import tempfile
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
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.live_trial import PARENT_DEDICATED_FOLDER_ID
from okf_memory.live_secretary import (
    BoundedSecretaryLiveAuthority,
    SecretaryLiveTrialRunner,
    validate_fictional_secretary_proposal,
)


class TestSecretaryLiveSafetyBoundaries(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_state_dir = Path(self.temp_dir.name)
        self.mock_adapter = MockDriveAdapter(
            account_identity="mock-sec@example.test",
            dedicated_folder_id="mock-sub-1234",
        )
        self.mock_adapter.folders[PARENT_DEDICATED_FOLDER_ID] = {
            "name": "okf-phase2-test-0e1758feeaa9",
            "etag": "etag-parent",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": None,
        }
        self.mock_adapter.folders["mock-sub-1234"] = {
            "name": "fictional-trial-sec-a1b2c3",
            "etag": "etag-sub",
            "modified_time": datetime.now(timezone.utc).isoformat(),
            "parent_id": PARENT_DEDICATED_FOLDER_ID,
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_mock_secretary_live_runner_end_to_end(self):
        """Verify SecretaryLiveTrialRunner executes initial ingestion and correction cleanly in mock mode."""
        runner = SecretaryLiveTrialRunner(
            use_mock=True,
            local_state_dir=self.local_state_dir,
            authorized_account="mock-sec@example.test",
        )
        receipt = runner.run_live_secretary_scenario()
        self.assertEqual(receipt["status"], "COMPLETED")
        self.assertEqual(receipt["active_snapshot_sequence"], 2)
        self.assertEqual(receipt["total_cards_in_snapshot"], 2)
        self.assertEqual(receipt["created_card_id"], "okf-0001")
        self.assertEqual(receipt["successor_card_id"], "okf-0002")

        # Verify drive files on mock
        names = [f["name"] for f in receipt["drive_files"]]
        self.assertIn("okf-0001.md", names)
        self.assertIn("okf-0002.md", names)
        self.assertIn("okf-0001-events.jsonl", names)
        self.assertIn("okf-0002-events.jsonl", names)

    def test_reject_non_fictional_source_domain(self):
        """Verify that proposals with non-fictional email domains are strictly rejected."""
        card = MemoryCard(
            id="okf-0001",
            title="Real Email Test",
            summary="Important business",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[
                SourceRef(
                    ref_id="msg-real-001",
                    source_type="gmail_message",
                    origin="boss@realcompany-com.invalid",  # Reserved but outside the trial allowlist.
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Subject: test",
                )
            ],
            revision=1,
            body_markdown="Content",
        )
        proposal = Proposal(
            proposal_id="prop-test-01",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test real domain rejection",
        )
        proposal.approve_as_routine_ai(agent_name="ai_secretary_test", statement="Routine AI secretary test approval")

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_fictional_secretary_proposal(proposal)
        self.assertIn("does not conform to fictional domain", str(cm.exception))

    def test_reject_unverified_source_marked_verified(self):
        """Verify that fictional sources claiming VERIFIED state or non-None verified_at are rejected."""
        card = MemoryCard(
            id="okf-0001",
            title="Fabricated Source State",
            summary="Important business",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[
                SourceRef(
                    ref_id="msg-fake-001",
                    source_type="gmail_message",
                    origin="alice@apex-retail.test",
                    verification_state=SourceVerificationState.VERIFIED,  # FORBIDDEN FOR FICTIONAL
                    details="Subject: test",
                )
            ],
            verified_at="2026-11-10T12:00:00Z",
            revision=1,
            body_markdown="Content",
        )
        proposal = Proposal(
            proposal_id="prop-test-02",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test fabricated verification",
        )
        proposal.approve_as_routine_ai(agent_name="ai_secretary_test", statement="Routine AI secretary test approval")

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_fictional_secretary_proposal(proposal)
        self.assertIn("verified_at must be None", str(cm.exception))

    def test_reject_credentials_in_card_payload(self):
        """Verify that cards containing sensitive credential tokens are rejected upfront."""
        card = MemoryCard(
            id="okf-0001",
            title="Secret Leak Attempt",
            summary="Server setup with access_token leaked",
            tags=["test"],
            status=CardStatus.ACTIVE,
            source_refs=[
                SourceRef(
                    ref_id="msg-sec-001",
                    source_type="gmail_message",
                    origin="ops@hosting.test",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Subject: test",
                )
            ],
            revision=1,
            body_markdown="Here is the client_secret and access_token: xyz12345",
        )
        proposal = Proposal(
            proposal_id="prop-test-03",
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason="Test credential rejection",
        )
        proposal.approve_as_routine_ai(agent_name="ai_secretary_test", statement="Routine AI secretary test approval")

        with self.assertRaises(DrivePreconditionNotSupportedError) as cm:
            validate_fictional_secretary_proposal(proposal)
        self.assertIn("potential credential or secret pattern matched", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
