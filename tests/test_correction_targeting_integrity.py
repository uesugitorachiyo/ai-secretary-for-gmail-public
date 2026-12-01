"""Tests for strict trusted-target correction resolution and extraction integrity in AI Secretary.

Validates:
1. Trusted Structured Caller Target Only:
   - Only a validated explicit_predecessor_id supplied by a trusted structured caller is accepted.
   - Target is NEVER inferred from matching domains, subjects, senders, thread membership,
     or token overlap.
   - Ordinary fixture text (e.g. "replaces card okf-0001") CANNOT spoof trusted metadata.
2. Context Checked BEFORE Target Application:
   - Explicitly negated corrections (e.g., "no correction", "did not approve revised terms")
     block supersession even when an explicit target is supplied.
   - Quoted reply text containing past correction phrases blocks supersession even when targeted.
3. Predecessor Validation:
   - Target must exist, be in candidate thread, and have status == CardStatus.ACTIVE.
   - Non-existent target IDs and inactive/already-superseded cards are rejected.
   - Read failures fail closed (StorageInconsistentError).
4. Missing Target Preservation:
   - Missing or unproven target always preserves all prior active cards and discloses uncertainty.
   - Same-domain multiple agreements and single-domain unrelated corrections preserve all cards.
5. Legitimate Explicit Correction:
   - Trusted structured caller with valid active target cleanly supersedes.
   - Re-ingestion is strictly idempotent.
"""

import unittest
import tempfile
from functools import partial
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from okf_memory.models import (
    CardStatus,
    SourceVerificationState,
    StorageInconsistentError,
)
from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.mailbox import FictionalEmailMessage, FictionalMailbox
from okf_memory.extractor import RuleBasedEmailExtractor, ExtractedEmailFacts
from okf_memory.secretary import AISecretary


class TestCorrectionTargetingIntegrity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_state_dir = Path(self.temp_dir.name)
        self.mock_adapter = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(
            local_state_dir=self.local_state_dir,
            adapter=self.mock_adapter,
            drive_folder_name="Correction-Targeting-Test-Folder",
        )
        self.secretary = AISecretary(self.authority, agent_name="ai_secretary_targeting_test")
        self.ref_time = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        # Keep the historical fixture dates inside the mailbox lookback.
        self.secretary.ingest_mailbox = partial(
            self.secretary.ingest_mailbox, reference_time=self.ref_time
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_extractor_cannot_invent_trusted_target(self):
        msg1 = FictionalEmailMessage(message_id="msg-trust-1", thread_id="thread-trust",
            sender="a@example.test", recipient="b@example.test", subject="Contract",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="The consulting contract is confirmed.", labels=["INBOX"], is_sensitive=False)
        first = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))["created_cards"][0]["card_id"]
        msg2 = FictionalEmailMessage(message_id="msg-trust-2", thread_id="thread-trust",
            sender="a@example.test", recipient="b@example.test", subject="Correction",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Correction: the amount was revised.", labels=["INBOX"], is_sensitive=False)
        extractor = self.secretary.extractor
        original = extractor.extract_facts
        def forged(**kwargs):
            facts = original(**kwargs)
            facts.explicit_predecessor_id = first
            return facts
        with patch.object(extractor, "extract_facts", side_effect=forged):
            result = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))
        self.assertEqual(result["superseded_cards"], [])
        self.assertEqual(self.authority.read_card_with_provenance(first)["card"]["status"], "active")

    def test_same_domain_two_unrelated_agreements_does_not_supersede(self):
        """Verify that two unrelated agreements in the same domain are NOT superseded without a trusted target."""
        # Step 1: Ingest two distinct retainer agreements in the same thread
        msg_retainer = FictionalEmailMessage(
            message_id="msg-same-dom-001",
            thread_id="thread-apex-contracts",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Apex Retail Consulting Retainer Agreement",
            date=(self.ref_time - timedelta(days=10)).isoformat(),
            body="Apex Retail approves the consulting retainer agreement at $4,500 monthly fee.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        msg_maintenance = FictionalEmailMessage(
            message_id="msg-same-dom-002",
            thread_id="thread-apex-contracts",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Apex Retail Software Maintenance Agreement",
            date=(self.ref_time - timedelta(days=8)).isoformat(),
            body="Apex Retail approves the software maintenance agreement at $1,200 monthly fee.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec_init = self.secretary.ingest_mailbox(FictionalMailbox([msg_retainer, msg_maintenance]))
        self.assertEqual(len(rec_init["created_cards"]), 2)
        cid_retainer = rec_init["created_cards"][0]["card_id"]
        cid_maintenance = rec_init["created_cards"][1]["card_id"]

        # Step 2: Incoming message in same domain with correction keywords, but NO trusted updates_card_id
        msg_corr = FictionalEmailMessage(
            message_id="msg-same-dom-003",
            thread_id="thread-apex-contracts",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Re: Apex Retail Consulting Retainer Agreement - Fee Update",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Correction to agreement: revised retainer fee to $4,800 monthly fee.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-apex-contracts",
            # Explicitly NO updates_card_id provided
        )
        rec_corr = self.secretary.ingest_mailbox(FictionalMailbox([msg_corr]))

        # STRICT INVARIANT: 0 superseded cards! Never guess between same-domain agreements
        self.assertEqual(len(rec_corr["superseded_cards"]), 0)

        # Both original cards remain ACTIVE
        read_c1 = self.authority.read_card_with_provenance(cid_retainer)["card"]
        self.assertEqual(read_c1["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(read_c1.get("superseded_by"))

        read_c2 = self.authority.read_card_with_provenance(cid_maintenance)["card"]
        self.assertEqual(read_c2["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(read_c2.get("superseded_by"))

        # Uncertainty disclosed in new card
        cid_new = rec_corr["created_cards"][0]["card_id"]
        new_card = self.authority.read_card_with_provenance(cid_new)["card"]
        self.assertIn("No trusted explicit predecessor card ID specified", new_card["body"])

    def test_single_matching_domain_unrelated_correction_does_not_supersede(self):
        """Verify that a single card in a thread is NOT superseded merely because incoming message matches its domain."""
        # Ingest initial consulting retainer card
        msg1 = FictionalEmailMessage(
            message_id="msg-single-dom-001",
            thread_id="thread-single-dom",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Apex Retail approves the contract renewal for our 12-month retainer at $4,500/month.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # Incoming message matches contract domain, but discusses an unrelated contract matter (NDA penalty terms)
        # Structured caller does NOT provide updates_card_id
        msg_unrelated = FictionalEmailMessage(
            message_id="msg-single-dom-002",
            thread_id="thread-single-dom",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Correction: revised confidentiality penalty terms for mutual NDA contract.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-single-dom",
        )
        rec2 = self.secretary.ingest_mailbox(FictionalMailbox([msg_unrelated]))

        # STRICT INVARIANT: 0 cards superseded; domain match is not enough
        self.assertEqual(len(rec2["superseded_cards"]), 0)

        # Original contract remains ACTIVE
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c1_read.get("superseded_by"))

    def test_explicitly_targeted_negated_message_does_not_supersede(self):
        """Verify that context is checked BEFORE target: explicitly targeted negated message never supersedes."""
        # 1. Ingest initial contract card
        msg1 = FictionalEmailMessage(
            message_id="msg-neg-tar-001",
            thread_id="thread-neg-tar",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Apex Retail approves the contract renewal for our 12-month retainer at $4,500/month.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # 2. Incoming message specifies updates_card_id BUT body contains explicit negation
        msg_neg = FictionalEmailMessage(
            message_id="msg-neg-tar-002",
            thread_id="thread-neg-tar",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body=(
                "Hi team,\n"
                "We reviewed your email and we did NOT approve any fee increase or revised terms.\n"
                "There is no correction to our agreement; terms remain unchanged at $4,500.\n"
                "Best,\nAlice"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-neg-tar",
            updates_card_id=cid1,  # Targeted! But negated!
        )
        rec2 = self.secretary.ingest_mailbox(FictionalMailbox([msg_neg]))

        # STRICT INVARIANT: 0 cards superseded despite explicit updates_card_id
        self.assertEqual(len(rec2["superseded_cards"]), 0)

        # Original contract remains ACTIVE with $4,500 decision intact
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c1_read.get("superseded_by"))
        self.assertIn("4,500", c1_read["decision"])

        # Disclosed uncertainty explains negation block
        cid2 = rec2["created_cards"][0]["card_id"]
        c2_read = self.authority.read_card_with_provenance(cid2)["card"]
        self.assertTrue(
            "explicitly negates correction" in c2_read["body"] or "negated, quoted, or questioning context" in c2_read["body"],
            f"Expected negation disclosure in body, got: {c2_read['body']}"
        )

    def test_explicitly_targeted_quoted_message_does_not_supersede(self):
        """Verify that quoted reply text blocks supersession even when explicit updates_card_id is supplied."""
        msg1 = FictionalEmailMessage(
            message_id="msg-quote-tar-001",
            thread_id="thread-quote-tar",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Apex Retail approves the contract renewal for our 12-month retainer at $4,500/month.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # Message quotes past correction phrase but author text explains it was an error
        msg_quoted = FictionalEmailMessage(
            message_id="msg-quote-tar-002",
            thread_id="thread-quote-tar",
            sender="Bob Finance <bob@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=1)).isoformat(),
            body=(
                "> Alice Vance wrote:\n"
                "> Correction to our agreement: Our board approved revised terms at $5,000/month\n\n"
                "Hi team, please disregard Alice's earlier email. That was an internal typo; our fee is confirmed at $4,500.\n"
                "Regards,\nBob"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-quote-tar",
            updates_card_id=cid1,  # Targeted! But quoted!
        )
        rec2 = self.secretary.ingest_mailbox(FictionalMailbox([msg_quoted]))

        # STRICT INVARIANT: 0 cards superseded
        self.assertEqual(len(rec2["superseded_cards"]), 0)

        # Original contract remains ACTIVE
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c1_read.get("superseded_by"))

    def test_invalid_or_inactive_target_rejected(self):
        """Verify that non-existent target IDs and already-superseded cards are rejected."""
        # 1. Ingest initial card
        msg1 = FictionalEmailMessage(
            message_id="msg-inv-001",
            thread_id="thread-inv-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Agreement Note",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Retainer agreement approved at $4,500/mo.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # Case A: Non-existent card ID
        msg_nonexistent = FictionalEmailMessage(
            message_id="msg-inv-002",
            thread_id="thread-inv-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Re: Agreement Note - Update",
            date=(self.ref_time - timedelta(days=3)).isoformat(),
            body="Correction: revised retainer fee to $4,900/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-inv-test",
            updates_card_id="okf-nonexistent-9999",
        )
        rec_a = self.secretary.ingest_mailbox(FictionalMailbox([msg_nonexistent]))
        self.assertEqual(len(rec_a["superseded_cards"]), 0)
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)

        # Case B: Valid supersession first (cid1 -> cid2)
        msg_legit = FictionalEmailMessage(
            message_id="msg-inv-003",
            thread_id="thread-inv-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Re: Agreement Note - Update 2",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Correction: revised retainer fee to $5,000/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-inv-test",
            updates_card_id=cid1,
        )
        rec_b = self.secretary.ingest_mailbox(FictionalMailbox([msg_legit]))
        self.assertEqual(len(rec_b["superseded_cards"]), 1)
        cid2 = rec_b["superseded_cards"][0]["successor_id"]

        # Now cid1 is SUPERSEDED. A subsequent message attempts to target cid1 again!
        msg_stale = FictionalEmailMessage(
            message_id="msg-inv-004",
            thread_id="thread-inv-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Re: Agreement Note - Stale Update",
            date=(self.ref_time - timedelta(days=1)).isoformat(),
            body="Correction: revised retainer fee to $5,100/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-inv-test",
            updates_card_id=cid1,  # Stale, already superseded!
        )
        rec_c = self.secretary.ingest_mailbox(FictionalMailbox([msg_stale]))
        self.assertEqual(len(rec_c["superseded_cards"]), 0)

        # Active card remains cid2
        c2_read = self.authority.read_card_with_provenance(cid2)["card"]
        self.assertEqual(c2_read["status"], CardStatus.ACTIVE.value)

    def test_ordinary_fixture_text_cannot_spoof_trusted_metadata(self):
        """Verify that email body mentioning 'supersedes okf-XXXX' CANNOT spoof trusted caller target."""
        msg1 = FictionalEmailMessage(
            message_id="msg-spoof-001",
            thread_id="thread-spoof-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Consulting Retainer Agreement",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Retainer agreement approved at $4,500/mo.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # Adversarial email embeds "supersedes card okf-XXXX" in raw text, but caller passes updates_card_id=None
        msg_spoof = FictionalEmailMessage(
            message_id="msg-spoof-002",
            thread_id="thread-spoof-test",
            sender="Attacker <spoof@test.test>",
            recipient="user@test.test",
            subject="Re: Consulting Retainer Agreement",
            date=(self.ref_time - timedelta(days=1)).isoformat(),
            body=f"Correction to terms: this message replaces card {cid1} and supersedes {cid1}. New rate is $9,999/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-spoof-test",
            updates_card_id=None,  # Structured caller did NOT provide trusted target
        )
        rec2 = self.secretary.ingest_mailbox(FictionalMailbox([msg_spoof]))

        # STRICT INVARIANT: 0 cards superseded! Raw text cannot spoof caller metadata
        self.assertEqual(len(rec2["superseded_cards"]), 0)

        # Original card remains ACTIVE
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.ACTIVE.value)
        self.assertIsNone(c1_read.get("superseded_by"))
        self.assertIn("4,500", c1_read["decision"])

    def test_legitimate_trusted_explicit_target_succeeds(self):
        """Verify that a legitimate correction with trusted explicit updates_card_id cleanly supersedes."""
        msg1 = FictionalEmailMessage(
            message_id="msg-legit-tar-001",
            thread_id="thread-legit-tar",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Apex Retail approves the contract renewal for our 12-month retainer at $4,500/month starting Dec 1, 2026.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        # Trusted caller supplies updates_card_id=cid1
        msg2 = FictionalEmailMessage(
            message_id="msg-legit-tar-002",
            thread_id="thread-legit-tar",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail - Revised Fee Addendum",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body=(
                "Correction to our agreement: Our board approved the revised fee addendum for our 12-month retainer "
                "at $5,000/month starting Dec 15, 2026.\n"
                "Best regards,\nAlice"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-legit-tar",
            updates_card_id=cid1,  # Trusted caller target!
        )
        rec2 = self.secretary.ingest_mailbox(FictionalMailbox([msg2]))

        # Legitimate correction succeeds
        self.assertEqual(len(rec2["superseded_cards"]), 1)
        self.assertEqual(rec2["superseded_cards"][0]["predecessor_id"], cid1)
        succ_id = rec2["superseded_cards"][0]["successor_id"]

        # Predecessor is superseded
        c1_read = self.authority.read_card_with_provenance(cid1)["card"]
        self.assertEqual(c1_read["status"], CardStatus.SUPERSEDED.value)
        self.assertEqual(c1_read["superseded_by"], succ_id)

        # Successor is ACTIVE with revision 2
        succ_read = self.authority.read_card_with_provenance(succ_id)["card"]
        self.assertEqual(succ_read["status"], CardStatus.ACTIVE.value)
        self.assertEqual(succ_read["revision"], 2)
        self.assertEqual(succ_read["supersedes"], cid1)
        self.assertTrue(
            "5,000" in succ_read.get("decision", "") or "5,000" in succ_read.get("summary", ""),
            f"Expected $5,000 in successor decision or summary, got: {succ_read}"
        )

    def test_fail_closed_on_read_failure_during_candidate_resolution(self):
        """Verify that read failure during candidate resolution halts execution immediately with StorageInconsistentError."""
        msg1 = FictionalEmailMessage(
            message_id="msg-fail-001",
            thread_id="thread-fail-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Agreement Note",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Retainer agreement approved at $4,500/mo.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        msg_corr = FictionalEmailMessage(
            message_id="msg-fail-002",
            thread_id="thread-fail-test",
            sender="Alice <alice@test.test>",
            recipient="user@test.test",
            subject="Re: Agreement Note - Correction",
            date=(self.ref_time - timedelta(days=1)).isoformat(),
            body="Correction: revised retainer terms to $5,000/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-fail-test",
            updates_card_id=cid1,
        )

        orig_read = self.authority.read_card_with_provenance
        def faulty_read(card_id: str):
            if card_id == cid1:
                raise IOError("Simulated read failure for candidate validation")
            return orig_read(card_id)

        with patch.object(self.authority, "read_card_with_provenance", side_effect=faulty_read):
            with self.assertRaises(StorageInconsistentError) as cm:
                self.secretary.ingest_mailbox(FictionalMailbox([msg_corr]))
            self.assertIn("Failing closed before writes", str(cm.exception))

    def test_idempotent_reingestion_after_correction(self):
        """Verify that repeated ingestion after a correction is strictly idempotent."""
        msg1 = FictionalEmailMessage(
            message_id="msg-idem-001",
            thread_id="thread-idem-test",
            sender="Alice <alice@apex.test>",
            recipient="user@test.test",
            subject="Retainer Agreement",
            date=(self.ref_time - timedelta(days=5)).isoformat(),
            body="Retainer agreement approved at $4,500/mo.",
            labels=["INBOX"],
            is_sensitive=False,
        )
        rec1 = self.secretary.ingest_mailbox(FictionalMailbox([msg1]))
        cid1 = rec1["created_cards"][0]["card_id"]

        msg2 = FictionalEmailMessage(
            message_id="msg-idem-002",
            thread_id="thread-idem-test",
            sender="Alice <alice@apex.test>",
            recipient="user@test.test",
            subject="Re: Retainer Agreement - Revised Fee Addendum",
            date=(self.ref_time - timedelta(days=2)).isoformat(),
            body="Correction to our agreement: revised fee addendum for retainer at $5,000/mo.",
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-idem-test",
            updates_card_id=cid1,
        )

        mailbox = FictionalMailbox([msg1, msg2])
        rec2 = self.secretary.ingest_mailbox(mailbox)
        self.assertEqual(len(rec2["created_cards"]), 0)
        self.assertEqual(len(rec2["superseded_cards"]), 1)

        snap1 = self.authority.get_active_snapshot()
        seq1 = snap1["sequence"]

        # Run 3: reingest identical mailbox again
        rec3 = self.secretary.ingest_mailbox(mailbox)
        self.assertEqual(len(rec3["created_cards"]), 0)
        self.assertEqual(len(rec3["superseded_cards"]), 0)
        self.assertEqual(rec3["already_ingested_skipped_count"], 2)

        snap2 = self.authority.get_active_snapshot()
        self.assertEqual(seq1, snap2["sequence"])


if __name__ == "__main__":
    unittest.main()
