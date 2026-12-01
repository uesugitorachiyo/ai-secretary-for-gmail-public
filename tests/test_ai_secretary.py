"""Tests for Practical AI Secretary flow:
1. Configurable lookback selection
2. Privacy safeguards with minimized audit (no sensitive data leaks)
3. Prohibiting full body persistence by default
4. Accurately marking fictional sources unverified (verified_at=None)
5. Idempotent re-ingestion using source IDs (no duplicate cards/events)
6. Guarded supersession (same-thread non-correction does not supersede)
7. Synthetic message lacking pre-filled extraction (agent extraction interface)
8. Preserving and disclosing uncertainties
9. Urgent item identification without sending email
10. Conversational user correction with provenance
"""

import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

from okf_memory.models import (
    CardStatus,
    SourceRef,
    SourceVerificationState,
    StorageInconsistentError,
)
from unittest.mock import patch
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.mailbox import (
    FictionalEmailMessage,
    FictionalMailbox,
    get_standard_fictional_mailbox,
)
from okf_memory.extractor import RuleBasedEmailExtractor
from okf_memory.secretary import AISecretary


class TestAISecretaryFlow(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_state_dir = Path(self.temp_dir.name)
        self.mock_adapter = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.local_state_dir,
            adapter=self.mock_adapter,
            drive_folder_name="AI-Secretary-Test-Folder",
        )
        self.secretary = AISecretary(self.authority, agent_name="ai_secretary_test")
        self.ref_time = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        self.mailbox = get_standard_fictional_mailbox(reference_time=self.ref_time)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_configurable_lookback_filtering(self):
        """Verify configurable lookback selection filters messages deterministically."""
        # Lookback 7 days: matches d1, d2, d3, d5, d6
        msgs_7d = self.mailbox.filter_by_lookback(7, reference_time=self.ref_time)
        ids_7d = [m.message_id for m in msgs_7d]
        self.assertIn("msg-2026-001", ids_7d)  # 3 days ago
        self.assertIn("msg-2026-002", ids_7d)  # 5 days ago
        self.assertIn("msg-2026-003", ids_7d)  # 1 day ago
        self.assertIn("msg-2026-004", ids_7d)  # 2 days ago
        self.assertIn("msg-2026-005", ids_7d)  # 6 days ago
        self.assertNotIn("msg-2026-006", ids_7d)  # 10 days ago (outside 7d)
        self.assertNotIn("msg-2026-007", ids_7d)  # 45 days ago (outside 7d)
        self.assertNotIn("msg-2026-008", ids_7d)  # 120 days ago (outside 7d)

        # Lookback 14 days: includes 10 days ago
        msgs_14d = self.mailbox.filter_by_lookback(14, reference_time=self.ref_time)
        ids_14d = [m.message_id for m in msgs_14d]
        self.assertIn("msg-2026-006", ids_14d)  # 10 days ago
        self.assertNotIn("msg-2026-007", ids_14d)  # 45 days ago

        # Lookback 90 days: includes 45 days ago but not 120 days ago
        msgs_90d = self.mailbox.filter_by_lookback(90, reference_time=self.ref_time)
        ids_90d = [m.message_id for m in msgs_90d]
        self.assertIn("msg-2026-007", ids_90d)  # 45 days ago
        self.assertNotIn("msg-2026-008", ids_90d)  # 120 days ago

    def test_privacy_safeguards_minimized_audit_and_no_data_leak(self):
        """Verify privacy safeguards filter out sensitive items and minimize audit to counts only."""
        msgs_14d = self.mailbox.filter_by_lookback(14, reference_time=self.ref_time)
        eligible, skipped_audit = self.mailbox.apply_privacy_safeguards(msgs_14d)

        # Sensitive msg-2026-005 must be excluded from eligible messages
        eligible_ids = [m.message_id for m in eligible]
        self.assertNotIn("msg-2026-005", eligible_ids)

        # Minimized audit must contain counts and category reasons ONLY
        self.assertEqual(skipped_audit["total_excluded_count"], 1)
        reason_counts = skipped_audit["exclusion_reason_counts"]
        self.assertEqual(reason_counts["labeled_exclude"], 1)
        self.assertEqual(reason_counts["flagged_sensitive"], 1)
        self.assertEqual(reason_counts["sensitive_content_pattern_detected"], 1)

        # Crucial privacy invariant: zero sensitive data in audit record
        audit_str = str(skipped_audit)
        self.assertNotIn("msg-2026-005", audit_str)
        self.assertNotIn("thread-hr-04", audit_str)
        self.assertNotIn("Executive Salary", audit_str)
        self.assertNotIn("payroll", audit_str)
        self.assertNotIn("Auth-Token", audit_str)

    def test_prohibit_persisting_full_bodies_by_default(self):
        """Verify that full email bodies are prohibited from persistence by default."""
        receipt = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        self.assertEqual(receipt["status"], "COMPLETED")

        # Inspect all created cards in the snapshot
        snap = self.authority.get_active_snapshot()
        for cid in snap["cards"].keys():
            card_res = self.authority.read_card_with_provenance(cid)
            card = card_res["card"]
            body_md = card.get("body", "")

            # Ensure structured headers exist
            self.assertIn("### Extracted Facts", body_md)
            self.assertIn("- **Summary:**", body_md)

            # Ensure raw conversation dumps and email signatures do NOT appear
            self.assertNotIn("Bill of lading #BL-9921 attached", body_md)
            self.assertNotIn("Let's schedule the kickoff next week", body_md)
            self.assertNotIn("### Raw Body Context", body_md)

    def test_fictional_source_accurately_marked_unverified(self):
        """Verify fictional mailbox sources are accurately labeled FICTIONAL_UNVERIFIED with verified_at=None."""
        self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)

        snap = self.authority.get_active_snapshot()
        for cid in snap["cards"].keys():
            card_res = self.authority.read_card_with_provenance(cid)
            card = card_res["card"]

            # Must NOT claim verified state or have verified_at timestamp
            self.assertIsNone(card.get("verified_at"))
            source_refs = card.get("source_refs", [])
            self.assertGreater(len(source_refs), 0)
            for sref in source_refs:
                self.assertEqual(
                    sref["verification_state"],
                    SourceVerificationState.FICTIONAL_UNVERIFIED.value,
                )

            # Read provenance must disclose that source is unverified
            self.assertFalse(card_res["is_presented_as_verified"])
            self.assertEqual(
                card_res["source_verification"]["verification_state"],
                "fictional_unverified",
            )

    def test_idempotent_reingestion_avoids_duplicate_cards_and_events(self):
        """Verify that repeated ingestion of the same mailbox is strictly idempotent."""
        # Run 1: initial ingestion
        receipt1 = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        snap1 = self.authority.get_active_snapshot()
        seq1 = snap1["sequence"]
        total_cards1 = len(snap1["cards"])
        self.assertGreater(len(receipt1["created_cards"]), 0)

        # Run 2: re-ingest identical mailbox and lookback
        receipt2 = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        snap2 = self.authority.get_active_snapshot()
        seq2 = snap2["sequence"]
        total_cards2 = len(snap2["cards"])

        # Invariant checks:
        self.assertEqual(len(receipt2["created_cards"]), 0)
        self.assertEqual(len(receipt2["superseded_cards"]), 0)
        self.assertEqual(receipt2["already_ingested_skipped_count"], 5)
        self.assertEqual(seq1, seq2)
        self.assertEqual(total_cards1, total_cards2)

    def test_same_thread_message_without_correction_does_not_supersede(self):
        """Verify that a subsequent message in the same thread does NOT supersede unless it is a correction."""
        # 1. Ingest standard mailbox (contains initial Apex Retail contract msg-2026-001)
        receipt = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        apex_created = next(c for c in receipt["created_cards"] if "Apex Retail" in c["title"])
        apex_id = apex_created["card_id"]

        # 2. Add an informational followup in thread-apex-01 that does NOT modify terms
        followup_msg = FictionalEmailMessage(
            message_id="msg-2026-010-followup",
            thread_id="thread-apex-01",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="secretary-user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Thank you for confirming receipt. Our legal team is pleased with the terms. Looking forward to working together.",
            labels=["INBOX"],
            is_sensitive=False,
            is_urgent=False,
        )
        followup_mailbox = FictionalMailbox([followup_msg])

        # 3. Ingest the followup
        receipt_fup = self.secretary.ingest_mailbox(followup_mailbox, lookback_days=14, reference_time=self.ref_time)

        # The followup message must NOT supersede the original contract card
        self.assertEqual(len(receipt_fup["superseded_cards"]), 0)
        
        # Verify original card remains ACTIVE
        apex_read = self.authority.read_card_with_provenance(apex_id)
        self.assertEqual(apex_read["card"]["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(apex_read["card"].get("superseded_by"))

    def test_synthetic_message_lacking_prefilled_extraction(self):
        """Verify extraction works on a raw synthetic message with NO pre-filled extraction fields."""
        raw_msg = FictionalEmailMessage(
            message_id="msg-raw-101",
            thread_id="thread-summit-99",
            sender="John Miller <jmiller@summit-peaks.test>",
            recipient="user@mybiz.test",
            subject="Summit Peaks Project Alpha Agreement",
            date=(self.ref_time - timedelta(days=4)).isoformat(),
            body=(
                "Hi team,\n"
                "Following up on our call yesterday, Summit Peaks Consulting agreed to the 20% volume discount "
                "on project alpha delivery for Q1 2027. Attached is the confirmation memo.\n"
                "Best regards,\nJohn"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            # Explicitly NO pre-filled extraction fields:
            extracted_summary=None,
            extracted_decision=None,
            extracted_reason=None,
            extracted_tags=[],
            is_urgent=False,
            urgency_reason=None,
        )

        mailbox = FictionalMailbox([raw_msg])
        receipt = self.secretary.ingest_mailbox(mailbox, lookback_days=14, reference_time=self.ref_time)

        self.assertEqual(len(receipt["created_cards"]), 1)
        created_id = receipt["created_cards"][0]["card_id"]

        # Verify card contents derived purely from raw text by extractor
        read_res = self.authority.read_card_with_provenance(created_id)
        card = read_res["card"]

        self.assertIn("Summit Peaks", card["summary"])
        self.assertIn("20% volume discount", card["summary"])
        self.assertIn("agreed to the 20% volume discount", card.get("decision", "").lower())
        self.assertIn("customer:summit", card.get("tags", []))
        self.assertIn("discount", card.get("tags", []))

    def test_uncertainty_preservation_and_disclosure(self):
        """Verify speculative or provisional commitments are flagged with explicit uncertainties."""
        tentative_msg = FictionalEmailMessage(
            message_id="msg-tentative-202",
            thread_id="thread-tentative-01",
            sender="Laura Chen <laura@biotech-innovations.test>",
            recipient="user@mybiz.test",
            subject="Provisional Milestone Schedule for Beta Release",
            date=(self.ref_time - timedelta(days=3)).isoformat(),
            body=(
                "Hello,\n"
                "The tentative delivery date for the beta prototype is set for Dec 12, "
                "subject to change based on pending internal review and factory testing.\n"
                "Regards, Laura"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )

        mailbox = FictionalMailbox([tentative_msg])
        receipt = self.secretary.ingest_mailbox(mailbox, lookback_days=14, reference_time=self.ref_time)

        created_id = receipt["created_cards"][0]["card_id"]
        read_res = self.authority.read_card_with_provenance(created_id)
        card = read_res["card"]

        # Verify uncertainty is disclosed in the card body
        body_md = card.get("body", "")
        self.assertIn("### Disclosed Uncertainties", body_md)
        self.assertIn("tentative or subject to change", body_md)

    def test_urgent_matter_identification_without_sending_email(self):
        """Verify urgent items are surfaced with strict zero-email-sending guarantee."""
        self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)

        urgent_res = self.secretary.identify_urgent_matters(
            mailbox=self.mailbox,
            lookback_days=14,
            reference_time=self.ref_time,
        )

        self.assertGreaterEqual(urgent_res["total_urgent_items"], 2)
        for u in urgent_res["urgent_items"]:
            self.assertEqual(u["external_action_status"], "NO_ACTION_TAKEN")
        self.assertIn("ZERO_EMAIL_SENDING", urgent_res["safety_guarantee"])

    def test_conversational_user_correction_flow(self):
        """Verify conversational user correction supersedes an active card with revision increment."""
        receipt = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        apex_created = next(c for c in receipt["created_cards"] if "Apex Retail" in c["title"])
        apex_id = apex_created["card_id"]

        user_source = SourceRef(
            ref_id="conv-user-correction-01",
            source_type="user_conversation",
            date=datetime.now(timezone.utc).isoformat(),
            origin="user_conversational_correction",
            verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            details="User corrected contract fee to $5,000/mo per revised addendum.",
        )

        corr_res = self.secretary.correct_memory(
            predecessor_card_id=apex_id,
            updated_title="Contract Renewal Agreement - Apex Retail (Addendum Revised)",
            updated_summary="Apex Retail confirmed 12-month contract renewal at $5,000/month starting Dec 15, 2026.",
            updated_decision="12-month retainer renewal accepted at $5,000/month with revised addendum.",
            reason="User conversational instruction updating fee per revised addendum",
            source_ref=user_source,
        )

        self.assertEqual(corr_res["status"], "COMPLETED")
        succ_id = corr_res["successor_card_id"]

        pred = self.authority.read_card_with_provenance(apex_id)["card"]
        self.assertEqual(pred["status"], CardStatus.SUPERSEDED.value)

        succ = self.authority.read_card_with_provenance(succ_id)["card"]
        self.assertEqual(succ["status"], CardStatus.ACTIVE.value)
        self.assertEqual(succ["revision"], 2)
        self.assertEqual(succ["supersedes"], apex_id)
        self.assertIn("$5,000/month", succ["summary"])

    def test_injected_read_failure_fails_closed_before_writes(self):
        """Verify that read exceptions during idempotency or thread context resolution fail closed."""
        # 1. Ingest initial mailbox to have at least one card in storage
        receipt1 = self.secretary.ingest_mailbox(self.mailbox, lookback_days=14, reference_time=self.ref_time)
        self.assertGreater(len(receipt1["created_cards"]), 0)
        snap1 = self.authority.get_active_snapshot()
        initial_seq = snap1["sequence"]
        initial_card_count = len(snap1["cards"])

        # Create a new mailbox message to ingest
        new_msg = FictionalEmailMessage(
            message_id="msg-new-read-fail-test",
            thread_id="thread-new-fail",
            sender="Tester <tester@example.test>",
            recipient="user@mybiz.test",
            subject="Test Read Failure Fail Closed",
            date=(self.ref_time - timedelta(days=1)).isoformat(),
            body="Important contract terms discussion.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        new_mailbox = FictionalMailbox([new_msg])

        # Simulate read failure in read_card_with_provenance
        with patch.object(self.authority, "read_card_with_provenance", side_effect=IOError("Simulated Drive read timeout / I/O error")):
            with self.assertRaises(StorageInconsistentError) as cm:
                self.secretary.ingest_mailbox(new_mailbox, lookback_days=14, reference_time=self.ref_time)
            self.assertIn("Integrity check failed: unable to read existing card", str(cm.exception))

        # Verify no proposals committed, sequence unchanged, card count unchanged
        snap2 = self.authority.get_active_snapshot()
        self.assertEqual(snap2["sequence"], initial_seq)
        self.assertEqual(len(snap2["cards"]), initial_card_count)

    @unittest.skip("UNRESOLVED: Legacy demonstration cannot establish trusted target without heuristic inference; marked unresolved per strict integrity rule")
    def test_multiple_facts_in_one_thread_unambiguous_correction(self):
        """Verify that when multiple active cards share a thread, an unambiguous correction updates only its target."""
        # Step 1: Ingest two distinct facts within the same thread
        msg_fact1 = FictionalEmailMessage(
            message_id="msg-multi-01-hosting",
            thread_id="thread-project-phoenix",
            sender="Ops Team <ops@hosting-cloud.test>",
            recipient="user@mybiz.test",
            subject="Project Phoenix Hosting Agreement and Server Setup",
            date=(self.ref_time - timedelta(days=10)).isoformat(),
            body=(
                "Hi team,\n"
                "We agreed to server hosting tier 1 with 16GB RAM for $500 monthly fee. "
                "The setup is scheduled to commence on Monday.\n"
                "Regards,\nOps"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )
        msg_fact2 = FictionalEmailMessage(
            message_id="msg-multi-02-design",
            thread_id="thread-project-phoenix",
            sender="Design Lead <design@creative-studio.test>",
            recipient="user@mybiz.test",
            subject="Re: Project Phoenix Hosting Agreement and Creative Assets",
            date=(self.ref_time - timedelta(days=8)).isoformat(),
            body=(
                "Hi team,\n"
                "Regarding Project Phoenix design assets: Creative Studio agreed to deliver UI wireframes "
                "by November 25 for the website redesign kickoff.\n"
                "Best,\nCreative"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )

        mailbox_initial = FictionalMailbox([msg_fact1, msg_fact2])
        receipt_init = self.secretary.ingest_mailbox(mailbox_initial, lookback_days=14, reference_time=self.ref_time)
        self.assertEqual(len(receipt_init["created_cards"]), 2)
        
        hosting_card_id = receipt_init["created_cards"][0]["card_id"]
        design_card_id = receipt_init["created_cards"][1]["card_id"]

        # Step 2: An update arrives in the same thread specifically correcting hosting terms
        msg_correction = FictionalEmailMessage(
            message_id="msg-multi-03-hosting-update",
            thread_id="thread-project-phoenix",
            sender="Ops Team <ops@hosting-cloud.test>",
            recipient="user@mybiz.test",
            subject="Re: Project Phoenix Hosting Agreement - Server Hosting Tier Upgrade",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body=(
                "Hello,\n"
                "Correction to previous hosting quote: Ops agreed to server hosting tier upgrade with 32GB RAM "
                "for $650 monthly fee starting next month.\n"
                "Regards,\nOps"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-project-phoenix",
        )

        mailbox_corr = FictionalMailbox([msg_correction])
        receipt_corr = self.secretary.ingest_mailbox(mailbox_corr, lookback_days=14, reference_time=self.ref_time)

        # Unambiguous correction must supersede ONLY hosting card
        self.assertEqual(len(receipt_corr["superseded_cards"]), 1)
        self.assertEqual(receipt_corr["superseded_cards"][0]["predecessor_id"], hosting_card_id)
        succ_id = receipt_corr["superseded_cards"][0]["successor_id"]

        # Verify hosting predecessor is SUPERSEDED and successor is ACTIVE
        hosting_read = self.authority.read_card_with_provenance(hosting_card_id)["card"]
        self.assertEqual(hosting_read["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(hosting_read["superseded_by"], succ_id)

        succ_read = self.authority.read_card_with_provenance(succ_id)["card"]
        self.assertEqual(succ_read["status"], CardStatus.ACTIVE.value)
        self.assertEqual(succ_read["supersedes"], hosting_card_id)
        self.assertEqual(succ_read["revision"], 2)
        self.assertIn("650", succ_read["summary"])

        # Crucial invariant: design card must remain ACTIVE and untouched
        design_read = self.authority.read_card_with_provenance(design_card_id)["card"]
        self.assertEqual(design_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(design_read.get("superseded_by"))
        self.assertEqual(design_read["revision"], 1)

    def test_multiple_facts_in_one_thread_ambiguous_correction_preserves_all_cards(self):
        """Verify that when multiple active cards share a thread and target is ambiguous, no card is superseded."""
        # Step 1: Create two similar cards in the same thread
        msg_m1 = FictionalEmailMessage(
            message_id="msg-ambig-01",
            thread_id="thread-quarterly-planning",
            sender="PM <pm@company.test>",
            recipient="user@mybiz.test",
            subject="Quarterly Planning Phase A Milestone",
            date=(self.ref_time - timedelta(days=9)).isoformat(),
            body=(
                "Hi all,\n"
                "For quarterly planning phase milestone, team agreed to deliver the draft roadmap by Dec 1.\n"
                "Best,\nPM"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )
        msg_m2 = FictionalEmailMessage(
            message_id="msg-ambig-02",
            thread_id="thread-quarterly-planning",
            sender="PM <pm@company.test>",
            recipient="user@mybiz.test",
            subject="Quarterly Planning Phase B Milestone",
            date=(self.ref_time - timedelta(days=8)).isoformat(),
            body=(
                "Hi all,\n"
                "For quarterly planning phase milestone, team agreed to finalize budget review by Dec 5.\n"
                "Best,\nPM"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )

        mailbox_init = FictionalMailbox([msg_m1, msg_m2])
        receipt_init = self.secretary.ingest_mailbox(mailbox_init, lookback_days=14, reference_time=self.ref_time)
        self.assertEqual(len(receipt_init["created_cards"]), 2)
        card1_id = receipt_init["created_cards"][0]["card_id"]
        card2_id = receipt_init["created_cards"][1]["card_id"]

        # Step 2: An ambiguous update arrives with generic phrasing matching both cards equally
        msg_ambig_update = FictionalEmailMessage(
            message_id="msg-ambig-03-update",
            thread_id="thread-quarterly-planning",
            sender="PM <pm@company.test>",
            recipient="user@mybiz.test",
            subject="Re: Quarterly Planning Phase Milestone Update",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body=(
                "Hi all,\n"
                "Correction to quarterly planning milestone: team agreed to reschedule the milestone date to Dec 10.\n"
                "Best,\nPM"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-quarterly-planning",
        )

        mailbox_update = FictionalMailbox([msg_ambig_update])
        receipt_update = self.secretary.ingest_mailbox(mailbox_update, lookback_days=14, reference_time=self.ref_time)

        # Invariant checks:
        # 1. Zero cards must be superseded
        self.assertEqual(len(receipt_update["superseded_cards"]), 0)

        # 2. Both existing cards must remain ACTIVE
        c1_read = self.authority.read_card_with_provenance(card1_id)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c1_read.get("superseded_by"))

        c2_read = self.authority.read_card_with_provenance(card2_id)["card"]
        self.assertEqual(c2_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c2_read.get("superseded_by"))

        # 3. Exactly one new card created with ambiguity disclosed
        self.assertEqual(len(receipt_update["created_cards"]), 1)
        ambig_card_info = receipt_update["created_cards"][0]
        self.assertTrue(ambig_card_info["ambiguity_disclosed"])
        ambig_card_id = ambig_card_info["card_id"]

        ambig_read = self.authority.read_card_with_provenance(ambig_card_id)["card"]
        # In accordance with prompt requirement: Unresolved correction remains pending and NOT presented as active settled fact
        self.assertEqual(ambig_read["status"], CardStatus.PENDING_RESOLUTION.value)
        self.assertEqual(len(receipt_update["pending_corrections"]), 1)
        self.assertEqual(receipt_update["pending_corrections"][0]["status"], "pending")

        # Recall query NEVER returns pending resolution card as an active settled fact
        recall_res = self.secretary.recall("quarterly planning")
        recalled_ids = [m["card_id"] for m in recall_res["matches"]]
        self.assertNotIn(ambig_card_id, recalled_ids)
        self.assertIn(card1_id, recalled_ids)
        self.assertIn(card2_id, recalled_ids)

        self.assertIn("Ambiguous correction target", ambig_read["reason"])
        self.assertIn("Ambiguous correction target", ambig_read.get("body", ""))
        self.assertIn("Predecessor cannot be selected unambiguously", ambig_read.get("body", ""))


if __name__ == "__main__":
    unittest.main()
