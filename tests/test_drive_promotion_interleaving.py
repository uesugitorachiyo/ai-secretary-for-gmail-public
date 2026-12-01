"""Deterministic interleaving tests for canonical promotion against concurrent Drive writers.

Foreign writes are injected at fixed points inside a single transaction by wrapping methods
on a MockDriveAdapter instance; the exact adapter type is kept, as the authority requires.
Covered writers: an uncoordinated external writer, a reparent into the folder, and a second
authority instance with its own copy of local state (so the local flock does not serialize it).

These are single-process, synthetic interleavings. They do not establish real Drive
behavior, distributed locking, or protection inside the remaining check-to-write gap,
which the final test documents explicitly.
"""

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from okf_memory.authority import SingleMacDriveAuthority
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.models import (
    CardStatus,
    ExternalEditDetectedError,
    MemoryCard,
    Proposal,
    SourceRef,
    SourceVerificationState,
)

FOLDER = "Interleaving-Test-OKF"


def _card(card_id: str, revision: int = 1, supersedes=None, summary: str = "Fictional renewal at $4,500/month.") -> MemoryCard:
    return MemoryCard(
        id=card_id,
        title="Fictional Contract Renewal",
        summary=summary,
        tags=["contract", "fictional"],
        status=CardStatus.ACTIVE,
        decision="Fictional decision",
        reason="Fictional correspondence",
        source_refs=[
            SourceRef(
                ref_id=f"msg-{card_id}",
                source_type="gmail_message",
                date="2026-11-10T10:00:00Z",
                origin="Fictional Sender <sender@example.test>",
                verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
            )
        ],
        revision=revision,
        supersedes=supersedes,
        body_markdown=f"# {card_id}\n{summary}\n",
    )


def _create(card_id: str) -> Proposal:
    prop = Proposal(
        proposal_id=f"prop-create-{card_id}",
        action_type="create",
        target_card_id=None,
        proposed_card=_card(card_id),
        reason="Fictional create",
    )
    prop.approve_as_routine_ai(agent_name="interleaving_test", statement=f"Routine create {card_id}")
    return prop


def _supersede(pred_id: str, succ_id: str, expected_revision: int = 1) -> Proposal:
    prop = Proposal(
        proposal_id=f"prop-sup-{succ_id}",
        action_type="supersede",
        target_card_id=pred_id,
        proposed_card=_card(succ_id, revision=expected_revision + 1, supersedes=pred_id,
                            summary=f"Fictional amendment recorded as {succ_id}."),
        expected_revision=expected_revision,
        reason="Fictional amendment",
    )
    prop.approve_as_routine_ai(agent_name="interleaving_test", statement=f"Routine supersede {pred_id}")
    return prop


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestDrivePromotionInterleaving(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.adapter = MockDriveAdapter()
        self.authority = SingleMacDriveAuthority(self.base / "state-a", self.adapter, FOLDER)
        self.root = self.adapter.get_or_create_root_folder(FOLDER)
        self.authority.execute_transaction(_create("okf-0001"), actor="interleaving_test")
        self.assertEqual(self.authority.get_active_snapshot()["sequence"], 1)

    def tearDown(self):
        self._tmp.cleanup()

    # --- helpers ---

    def _inject_after_create(self, when, action, before: bool = False):
        """Run `action` once, around the first create_file whose name satisfies `when`."""
        original = self.adapter.create_file
        fired = []

        def hooked(name, content, parent_id=None, mime_type="text/markdown"):
            trigger = not fired and when(name)
            if trigger:
                fired.append(name)
                if before:
                    action()
            result = original(name, content, parent_id=parent_id, mime_type=mime_type)
            if trigger and not before:
                action()
            return result

        self.adapter.create_file = hooked
        return fired

    def _during_staging(self, action):
        # The staged intent is the first Drive write after every pre-check has passed.
        return self._inject_after_create(lambda n: n.startswith("staged-tx-"), action)

    def _before_staging(self, action):
        # After every pre-check, before this transaction has left any staged file on Drive.
        # A second instance that runs later sees those staged files and refuses on its own.
        return self._inject_after_create(lambda n: n.startswith("staged-tx-"), action, before=True)

    def _files_named(self, name):
        return [f for f in self.adapter.list_files(parent_id=self.root.file_id) if f.name == name]

    def _assert_failed_closed(self, proposal, expected_sequence: int = 1):
        with self.assertRaises(ExternalEditDetectedError):
            self.authority.execute_transaction(proposal, actor="interleaving_test")
        self.assertTrue(self.authority.latch_file.is_file(), "uncertain outcome must latch the authority")
        snap = self.authority.get_active_snapshot()
        self.assertEqual(snap["sequence"], expected_sequence, "snapshot must not advance")
        self.assertNotIn(proposal.proposed_card.id, snap["cards"])

    def _second_instance(self) -> SingleMacDriveAuthority:
        """A different authority instance whose local state is a copy of instance A's state."""
        state_b = self.base / "state-b"
        shutil.copytree(self.authority.local_state_dir, state_b,
                        ignore=shutil.ignore_patterns(".authority.lock", ".pending_decision.lock"))
        return SingleMacDriveAuthority(state_b, self.adapter, FOLDER)

    # --- uncoordinated external writer ---

    def test_foreign_event_log_created_mid_transaction_is_not_absorbed(self):
        forged = json.dumps({
            "card_id": "okf-0002", "action": "create", "actor": "foreign_writer",
            "approval_classification": "simulated_test_approval", "is_simulated": True, "digest": "sha256:forged",
        }) + "\n"
        fired = self._during_staging(lambda: self.adapter.create_file(
            "okf-0002-events.jsonl", forged, parent_id=self.root.file_id, mime_type="application/jsonl"))

        self._assert_failed_closed(_create("okf-0002"))
        self.assertTrue(fired)
        logs = self._files_named("okf-0002-events.jsonl")
        self.assertEqual(len(logs), 1)
        self.assertEqual(self.adapter.get_file_content(logs[0].file_id), forged,
                         "authority must not append to or adopt an unindexed foreign event log")
        self.assertEqual(self._files_named("okf-0002.md"), [], "no canonical card should be promoted")

    def test_foreign_card_created_mid_transaction_is_not_overwritten(self):
        self._during_staging(lambda: self.adapter.create_file(
            "okf-0002.md", "FOREIGN FICTIONAL CONTENT\n", parent_id=self.root.file_id))

        self._assert_failed_closed(_create("okf-0002"))
        cards = self._files_named("okf-0002.md")
        self.assertEqual(len(cards), 1)
        self.assertEqual(self.adapter.get_file_content(cards[0].file_id), "FOREIGN FICTIONAL CONTENT\n")

    def test_foreign_card_reparented_into_folder_mid_transaction_is_not_overwritten(self):
        def reparent_in():
            # Mock-only emulation of an external Drive move: the adapter cannot reparent.
            outside = self.adapter.create_file("okf-0002.md", "MOVED IN FICTIONAL CONTENT\n", parent_id="mock-other-folder")
            self.adapter.files[outside.file_id]["parent_id"] = self.root.file_id

        self._during_staging(reparent_in)
        self._assert_failed_closed(_create("okf-0002"))
        cards = self._files_named("okf-0002.md")
        self.assertEqual(len(cards), 1)
        self.assertEqual(self.adapter.get_file_content(cards[0].file_id), "MOVED IN FICTIONAL CONTENT\n")

    def test_duplicate_created_after_canonical_create_blocks_snapshot_advance(self):
        self._inject_after_create(lambda n: n == "okf-0002.md", lambda: self.adapter.create_file(
            "okf-0002.md", "LATE FOREIGN DUPLICATE\n", parent_id=self.root.file_id))

        self._assert_failed_closed(_create("okf-0002"))
        self.assertEqual(len(self._files_named("okf-0002.md")), 2, "both files are preserved for inspection")

    def test_overwrite_after_promotion_readback_blocks_snapshot_advance(self):
        def overwrite_card():
            [card_file] = self._files_named("okf-0002.md")
            self.adapter.update_file(card_file.file_id, "OVERWRITTEN AFTER READBACK\n")

        # The card has been promoted and read back by the time its event log is created.
        self._inject_after_create(lambda n: n == "okf-0002-events.jsonl", overwrite_card)
        self._assert_failed_closed(_create("okf-0002"))

    def test_predecessor_edited_during_staging_is_not_overwritten(self):
        [pred] = self._files_named("okf-0001.md")
        edited = self.adapter.get_file_content(pred.file_id) + "\nExternal fictional note.\n"
        self._during_staging(lambda: self.adapter.update_file(pred.file_id, edited))

        self._assert_failed_closed(_supersede("okf-0001", "okf-0002"))
        self.assertEqual(self.adapter.get_file_content(pred.file_id), edited)
        self.assertEqual(self._files_named("okf-0002.md"), [], "no canonical mutation before the conflict check")

    # --- different authority instance (separate local state, no shared flock) ---

    def test_second_instance_create_of_same_card_is_not_overwritten(self):
        other = self._second_instance()
        results = []
        self._before_staging(lambda: results.append(other.execute_transaction(_create("okf-0002"), actor="instance_b")))

        self._assert_failed_closed(_create("okf-0002"))
        self.assertTrue(results and results[0]["success"], "instance B committed inside A's window")
        b_card = other.get_active_snapshot()["cards"]["okf-0002"]
        [card_file] = self._files_named("okf-0002.md")
        self.assertEqual(card_file.file_id, b_card["file_id"])
        self.assertEqual(_sha(self.adapter.get_file_content(card_file.file_id)), b_card["sha256"],
                         "instance B's committed card must not be overwritten by instance A")

    def test_second_instance_supersede_of_same_predecessor_is_not_overwritten(self):
        other = self._second_instance()
        self._before_staging(lambda: other.execute_transaction(_supersede("okf-0001", "okf-0003"), actor="instance_b"))

        self._assert_failed_closed(_supersede("okf-0001", "okf-0002"))
        b_pred = other.get_active_snapshot()["cards"]["okf-0001"]
        [pred] = self._files_named("okf-0001.md")
        self.assertEqual(_sha(self.adapter.get_file_content(pred.file_id)), b_pred["sha256"])
        self.assertEqual(b_pred["superseded_by"], "okf-0003")
        self.assertEqual(self._files_named("okf-0002.md"), [])

    def test_second_instance_started_after_staging_refuses_without_mutation(self):
        """Pre-existing behavior: B sees A's staged files as unmanaged and stops before writing."""
        other = self._second_instance()
        errors = []

        def run_b():
            try:
                other.execute_transaction(_create("okf-0002"), actor="instance_b")
            except ExternalEditDetectedError as exc:
                errors.append(exc)

        self._during_staging(run_b)
        result = self.authority.execute_transaction(_create("okf-0003"), actor="interleaving_test")
        self.assertEqual(len(errors), 1)
        self.assertTrue(result["success"])
        self.assertEqual(self._files_named("okf-0002.md"), [])
        self.assertFalse(other.journal_file.is_file())
        self.assertTrue(self.authority.detect_external_edits(self.root.file_id)["clean"])

    def test_uninterrupted_transactions_still_commit(self):
        self.authority.execute_transaction(_create("okf-0002"), actor="interleaving_test")
        result = self.authority.execute_transaction(_supersede("okf-0001", "okf-0003"), actor="interleaving_test")
        self.assertTrue(result["success"])
        self.assertEqual(self.authority.get_active_snapshot()["sequence"], 3)
        self.assertTrue(self.authority.detect_external_edits(self.root.file_id)["clean"])
        self.assertFalse(self.authority.latch_file.is_file())

    # --- documented residual limitation ---

    def test_residual_write_inside_check_to_update_gap_is_lost_undetected(self):
        """Characterizes, not endorses: a write landing between the final check and the update is lost.

        The Drive update path has no conditional write, so the authority cannot observe this
        interleaving. If this test starts failing, re-evaluate the documented limitation.
        """
        [pred] = self._files_named("okf-0001.md")
        original_update = self.adapter.update_file

        def racing_update(file_id, content, expected_etag=None):
            if file_id == pred.file_id:
                self.adapter.update_file = original_update
                original_update(file_id, "FOREIGN WRITE IN GAP\n")
            return original_update(file_id, content, expected_etag=expected_etag)

        self.adapter.update_file = racing_update
        result = self.authority.execute_transaction(_supersede("okf-0001", "okf-0002"), actor="interleaving_test")
        self.assertTrue(result["success"])
        self.assertNotIn("FOREIGN WRITE IN GAP", self.adapter.get_file_content(pred.file_id))


if __name__ == "__main__":
    unittest.main()
