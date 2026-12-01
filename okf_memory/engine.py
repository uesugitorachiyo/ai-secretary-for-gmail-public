"""Engine for OKF Shared Memory operations: search, proposal, commit, supersession, and integrity."""

from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
from datetime import datetime, timezone
import os
import json
import uuid
import re
try:
    import fcntl
except ImportError:
    fcntl = None

from .models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    HistoryEvent,
    Proposal,
    UnapprovedWriteError,
    ConcurrentWriterLockError,
    StorageInconsistentError,
)
from .storage import OKFStorage


class ConcurrencyConflictError(Exception):
    """Raised when expected revision does not match current card revision."""
    pass


class IntegrityError(Exception):
    """Raised when an integrity check fails."""
    pass


class SearchResult:
    def __init__(
        self,
        query: str,
        active_cards: List[MemoryCard],
        superseded_cards: List[MemoryCard],
        archived_cards: List[MemoryCard],
        unreadable_cards: Optional[List[str]] = None,
    ):
        self.query = query
        self.active_cards = active_cards
        self.superseded_cards = superseded_cards
        self.archived_cards = archived_cards
        self.unreadable_cards = unreadable_cards or []

    @property
    def is_incomplete(self) -> bool:
        return len(self.unreadable_cards) > 0

    @property
    def total_matches(self) -> int:
        return len(self.active_cards) + len(self.superseded_cards) + len(self.archived_cards)

    @property
    def is_empty(self) -> bool:
        return self.total_matches == 0

    def to_dict(self) -> Dict[str, Any]:
        res = {
            "query": self.query,
            "total_matches": self.total_matches,
            "is_empty": self.is_empty,
            "is_incomplete": self.is_incomplete,
            "active_cards": [c.to_dict() for c in self.active_cards],
            "superseded_cards": [c.to_dict() for c in self.superseded_cards],
            "archived_cards": [c.to_dict() for c in self.archived_cards],
            "disclaimer": "Search results are candidate matches only. A zero-result search means 'not found' in indexed cards, not proof of nonexistence. Read full card and verify current status before acting.",
        }
        if self.is_incomplete:
            res["unreadable_cards"] = self.unreadable_cards
            res["warning"] = (
                f"WARNING: Search results are INCOMPLETE. Storage contains {len(self.unreadable_cards)} "
                f"unreadable or corrupted card file(s): {self.unreadable_cards}. "
                "Unreadable cards were excluded from search. Run check_integrity() for diagnostic details."
            )
        return res


class OKFEngine:
    def __init__(self, root_dir: Path):
        self.storage = OKFStorage(root_dir)

    def initialize(self) -> bool:
        return self.storage.initialize()

    def generate_next_id(self) -> str:
        cards = self.storage.list_all_cards()
        max_num = 0
        pattern = re.compile(r"^okf-(\d+)$")
        for c in cards:
            m = pattern.match(c.id)
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"okf-{max_num + 1:04d}"

    def search(self, query: str, fail_closed: bool = True) -> SearchResult:
        """Search across cards.
        
        Evaluates title, summary, tags, decision, body.
        Separates active matches from superseded or archived matches.
        Fails closed if an uncommitted transaction is pending.
        Fails closed if corrupt/unreadable cards exist when fail_closed=True.
        When fail_closed=False, returns readable matches and explicitly reports unreadable_cards.
        """
        if self.storage.has_uncommitted_transaction():
            pending = self.storage.has_uncommitted_transaction()
            raise StorageInconsistentError(
                f"Cannot search: storage has an unrecovered partial write from transaction {pending.get('tx_id')}."
            )

        valid_cards, unreadable_files = self.storage.scan_cards(check_pending=True)

        if unreadable_files and fail_closed:
            first_path, first_err = unreadable_files[0]
            raise StorageInconsistentError(
                f"Cannot perform complete search: corrupted or unreadable card '{first_path.name}': {first_err}. "
                f"Failing closed to prevent silent retrieval omissions ({len(unreadable_files)} unreadable card(s)). "
                "Run check_integrity() for diagnostic details, or pass fail_closed=False to explicitly inspect partial results."
            )

        unreadable_names = [p.name for p, _ in unreadable_files]
        raw_tokens = [t.lower() for t in query.split() if t.strip()]
        stop_words = {"a", "an", "the", "in", "on", "at", "to", "for", "of", "and", "or", "is"}
        tokens = [t for t in raw_tokens if t not in stop_words]
        if not tokens:
            tokens = raw_tokens

        active_matches = []
        superseded_matches = []
        archived_matches = []

        for card in valid_cards:
            searchable_text = f"{card.id} {card.title} {card.summary} {' '.join(card.tags)} {card.decision or ''} {card.reason or ''} {card.body_markdown}".lower()
            if not tokens or all(tok in searchable_text for tok in tokens):
                if card.status == CardStatus.ACTIVE:
                    active_matches.append(card)
                elif card.status == CardStatus.SUPERSEDED:
                    superseded_matches.append(card)
                elif card.status == CardStatus.ARCHIVED:
                    archived_matches.append(card)

        return SearchResult(query, active_matches, superseded_matches, archived_matches, unreadable_cards=unreadable_names)

    def read_card_with_provenance(self, card_id: str) -> Dict[str, Any]:
        """Read card along with full provenance, history, and supersession links."""
        card = self.storage.read_card(card_id)
        history = self.storage.read_history(card_id)

        predecessor_link_state = "none_recorded"
        predecessor_link_error = None
        superseded_card = None

        if card.supersedes:
            if not self.storage.card_exists(card.supersedes):
                predecessor_link_state = "missing"
                predecessor_link_error = f"Referenced predecessor card '{card.supersedes}' not found in storage."
            else:
                try:
                    target_obj = self.storage.read_card(card.supersedes)
                    superseded_card = target_obj.to_dict()
                    superseded_card["body"] = target_obj.body_markdown
                    predecessor_link_state = "available"
                except Exception as e:
                    predecessor_link_state = "unreadable"
                    predecessor_link_error = f"Referenced predecessor card '{card.supersedes}' is corrupted or unreadable: {e}"

        successor_link_state = "none_recorded"
        successor_link_error = None
        successor_card = None

        if card.superseded_by:
            if not self.storage.card_exists(card.superseded_by):
                successor_link_state = "missing"
                successor_link_error = f"Referenced successor card '{card.superseded_by}' not found in storage."
            else:
                try:
                    succ_obj = self.storage.read_card(card.superseded_by)
                    successor_card = succ_obj.to_dict()
                    successor_card["body"] = succ_obj.body_markdown
                    successor_link_state = "available"
                except Exception as e:
                    successor_link_state = "unreadable"
                    successor_link_error = f"Referenced successor card '{card.superseded_by}' is corrupted or unreadable: {e}"
        elif card.status == CardStatus.SUPERSEDED:
            successor_link_state = "unspecified"
            successor_link_error = "Card is marked superseded but 'superseded_by' link is omitted or null."

        # Check for unverified sources
        unverified_sources = [
            s.to_dict() for s in card.source_refs
            if s.verification_state in (SourceVerificationState.UNVERIFIED, SourceVerificationState.FICTIONAL_UNVERIFIED, SourceVerificationState.UNKNOWN)
        ]

        predecessor_body_omitted = bool(
            card.supersedes
            and not card.body_markdown.strip()
            and superseded_card
            and superseded_card.get("body", "").strip()
        )

        has_link_warning = (
            predecessor_link_state in ("missing", "unreadable")
            or successor_link_state in ("missing", "unreadable", "unspecified")
        )

        integrity_notes = []
        if has_link_warning:
            integrity_notes.append("Card read with integrity warnings (unavailable correction links).")
            if predecessor_link_state in ("missing", "unreadable"):
                integrity_notes.append(
                    f"WARNING: Predecessor link '{card.supersedes}' is unavailable ({predecessor_link_state}): {predecessor_link_error}. "
                    "Predecessor facts and baseline content cannot be verified."
                )
            if successor_link_state in ("missing", "unreadable", "unspecified"):
                if card.status == CardStatus.SUPERSEDED:
                    integrity_notes.append(
                        f"WARNING: Card is superseded but successor link is unavailable ({successor_link_state}): {successor_link_error}. "
                        "Current valid facts cannot be determined from this record alone."
                    )
                else:
                    integrity_notes.append(
                        f"WARNING: Successor link '{card.superseded_by}' is unavailable ({successor_link_state}): {successor_link_error}."
                    )
        elif unverified_sources:
            integrity_notes.append("Card read with unverified sources.")
        else:
            integrity_notes.append("Verified full card read with all referenced correction links available.")

        if card.status != CardStatus.ACTIVE:
            integrity_notes.append(f"WARNING: Card status is '{card.status.value}'.")
        if card.superseded_by and successor_link_state == "available":
            integrity_notes.append(f"Card is superseded by {card.superseded_by}.")
        if unverified_sources:
            integrity_notes.append(f"Contains {len(unverified_sources)} unverified or fictional sources.")
        else:
            integrity_notes.append("All sources recorded.")
        if predecessor_body_omitted:
            integrity_notes.append(
                f"NOTICE: Successor body is omitted/empty. Predecessor card '{card.supersedes}' contains body content/deliverables "
                f"which were not automatically copied forward. Predecessor facts must not be assumed valid without review, "
                f"and remain preserved and accessible in 'supersedes_card'."
            )

        unknown_successor_disclaimer = (
            "Absence of a recorded successor in this local store does not prove absence of unknown out-of-band corrections or external replies."
        )
        integrity_notes.append(unknown_successor_disclaimer)

        return {
            "card": card.to_dict(),
            "body": card.body_markdown,
            "status": card.status.value,
            "revision": card.revision,
            "updated_at": card.updated_at,
            "sources": [s.to_dict() for s in card.source_refs],
            "unverified_sources_count": len(unverified_sources),
            "unverified_sources": unverified_sources,
            "has_unverified_sources": len(unverified_sources) > 0,
            "history": [e.to_dict() for e in history],
            "supersedes_card": superseded_card,
            "successor_card": successor_card,
            "predecessor_link_state": predecessor_link_state,
            "predecessor_link_error": predecessor_link_error,
            "successor_link_state": successor_link_state,
            "successor_link_error": successor_link_error,
            "has_unavailable_correction_links": has_link_warning,
            "unknown_successor_disclaimer": unknown_successor_disclaimer,
            "predecessor_body_omitted": predecessor_body_omitted,
            "retrieval_integrity_note": " ".join(integrity_notes),
        }

    def check_duplicates(self, title: str, summary: str, tags: List[str]) -> List[str]:
        """Detect potential duplicate or conflicting cards."""
        all_cards = self.storage.list_all_cards()
        warnings = []
        norm_title = title.strip().lower()

        for c in all_cards:
            if c.status != CardStatus.ACTIVE:
                continue
            c_norm_title = c.title.strip().lower()
            if norm_title == c_norm_title:
                warnings.append(f"Exact title match with active card {c.id}: '{c.title}'")
            elif norm_title in c_norm_title or c_norm_title in norm_title:
                warnings.append(f"Close title substring overlap with active card {c.id}: '{c.title}'")

            # Tag overlap check
            common_tags = set(t.lower() for t in tags).intersection(set(t.lower() for t in c.tags))
            if len(common_tags) >= 2 and len(tags) >= 2:
                warnings.append(f"High tag overlap with active card {c.id} ({c.title}): tags {list(common_tags)}")

        return warnings

    def propose_create(
        self,
        title: str,
        summary: str,
        tags: List[str],
        source_refs: List[SourceRef],
        decision: Optional[str] = None,
        reason: Optional[str] = None,
        body_markdown: str = "",
    ) -> Proposal:
        """Create a proposal for a new memory card with duplicate checks."""
        warnings = self.check_duplicates(title, summary, tags)
        next_id = self.generate_next_id()
        now = datetime.now(timezone.utc).isoformat()

        card = MemoryCard(
            id=next_id,
            title=title,
            summary=summary,
            tags=tags,
            status=CardStatus.ACTIVE,
            decision=decision,
            reason=reason,
            source_refs=source_refs,
            created_at=now,
            updated_at=now,
            revision=1,
            body_markdown=body_markdown,
        )

        proposal_id = f"prop-{uuid.uuid4().hex[:8]}"
        return Proposal(
            proposal_id=proposal_id,
            action_type="create",
            target_card_id=None,
            proposed_card=card,
            reason=reason or "Initial memory creation proposal",
            duplicate_warnings=warnings,
        )

    def commit_create(self, proposal: Proposal, actor: str = "antigravity") -> MemoryCard:
        """Commit an approved creation proposal.
        
        Enforces:
        1. Explicit user approval on the proposal.
        2. Acquisition of exclusive writer lock.
        3. Transaction journal boundary with backup for multi-file update.
        """
        if not proposal.is_approved:
            raise UnapprovedWriteError(
                f"Write rejected: Proposal {proposal.proposal_id} for '{proposal.proposed_card.title}' has not been approved by the user."
            )
        if not proposal.is_verified_approval():
            raise UnapprovedWriteError(
                f"Write rejected: Proposal {proposal.proposal_id} digest mismatch - content was modified after approval."
            )

        if proposal.action_type != "create":
            raise ValueError(f"Expected action_type 'create', got '{proposal.action_type}'")

        card = proposal.proposed_card
        if card.supersedes is not None:
            raise ValueError(f"Create proposal proposed_card must not specify supersedes: got '{card.supersedes}'")
        if card.status != CardStatus.ACTIVE:
            raise ValueError(f"Create proposal proposed_card must have ACTIVE status, got '{card.status.value}'")
        if card.revision != 1:
            raise ValueError(f"Create proposal proposed_card must have revision 1, got r{card.revision}")

        self.storage.acquire_lock(holder=actor)
        try:
            if self.storage.card_exists(card.id):
                raise ConcurrencyConflictError(
                    f"Card ID '{card.id}' already exists in storage; cannot overwrite during create."
                )

            tx_id = f"tx-{uuid.uuid4().hex[:8]}"
            pre_existing = [self.storage.index_file]
            new_files = [self.storage.card_path(card.id), self.storage.history_path(card.id)]
            self.storage.begin_transaction(tx_id, "create", pre_existing, new_files)

            self.storage.write_card(card)

            event = HistoryEvent(
                event_id=f"evt-{uuid.uuid4().hex[:8]}",
                card_id=card.id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                event_type="create",
                actor=actor,
                revision=card.revision,
                reason=proposal.reason,
                diff_summary={"title": card.title, "summary": card.summary, "tags": card.tags},
            )
            self.storage.append_history(event)
            self.storage.rebuild_index()
            self.storage.commit_transaction()
            return card
        finally:
            self.storage.release_lock()

    def propose_supersede(
        self,
        target_card_id: str,
        expected_revision: int,
        new_title: str,
        new_summary: str,
        new_tags: List[str],
        new_source_refs: List[SourceRef],
        correction_reason: str,
        new_decision: Optional[str] = None,
        new_body_markdown: str = "",
    ) -> Tuple[Proposal, MemoryCard]:
        """Propose superseding an existing card with a new corrected card.
        
        Validates expected revision to avoid silent overwrites.
        """
        current_card = self.storage.read_card(target_card_id)
        if current_card.revision != expected_revision:
            raise ConcurrencyConflictError(
                f"Revision conflict on card {target_card_id}: expected r{expected_revision}, but card is at r{current_card.revision}."
            )

        new_id = self.generate_next_id()
        now = datetime.now(timezone.utc).isoformat()

        new_card = MemoryCard(
            id=new_id,
            title=new_title,
            summary=new_summary,
            tags=new_tags,
            status=CardStatus.ACTIVE,
            decision=new_decision,
            reason=correction_reason,
            source_refs=new_source_refs,
            created_at=now,
            updated_at=now,
            revision=1,
            supersedes=target_card_id,
            body_markdown=new_body_markdown,
        )

        warnings: List[str] = []
        if not new_body_markdown.strip() and current_card.body_markdown.strip():
            warnings.append(
                f"[OMITTED SUCCESSOR BODY] Target predecessor card '{target_card_id}' contains body content/deliverables, "
                f"but successor body was not provided. Predecessor facts are not automatically asserted as valid without review "
                f"and were not copied forward. Predecessor body remains preserved and accessible on card '{target_card_id}'."
            )

        proposal_id = f"prop-{uuid.uuid4().hex[:8]}"
        proposal = Proposal(
            proposal_id=proposal_id,
            action_type="supersede",
            target_card_id=target_card_id,
            proposed_card=new_card,
            reason=correction_reason,
            expected_revision=expected_revision,
            warnings=warnings,
        )

        return proposal, current_card

    def commit_supersede(self, proposal: Proposal, actor: str = "antigravity") -> Tuple[MemoryCard, MemoryCard]:
        """Commit an approved supersession.
        
        Enforces:
        1. Explicit user approval on proposal.
        2. Acquisition of exclusive writer lock.
        3. Revision pre-check on target card.
        4. Transaction journal boundary with backup of target card and index.
        5. Atomic writes and commit.
        """
        if not proposal.is_approved:
            raise UnapprovedWriteError(
                f"Write rejected: Proposal {proposal.proposal_id} for superseding {proposal.target_card_id} has not been approved by the user."
            )
        if not proposal.is_verified_approval():
            raise UnapprovedWriteError(
                f"Write rejected: Proposal {proposal.proposal_id} digest mismatch - content was modified after approval."
            )

        if proposal.action_type != "supersede" or not proposal.target_card_id:
            raise ValueError(f"Invalid proposal action_type for commit_supersede: {proposal.action_type}")

        new_card = proposal.proposed_card
        if new_card.supersedes != proposal.target_card_id:
            raise ValueError(
                f"Proposed card supersedes link ('{new_card.supersedes}') does not match proposal target ('{proposal.target_card_id}')."
            )
        if new_card.id == proposal.target_card_id:
            raise ValueError(
                f"Self-supersede invalid: proposed card id ('{new_card.id}') matches target ('{proposal.target_card_id}')."
            )
        if new_card.status != CardStatus.ACTIVE:
            raise ValueError(f"Proposed card status must be ACTIVE, got '{new_card.status.value}'.")
        if proposal.expected_revision is None:
            raise ValueError("Supersede proposal must specify expected_revision.")

        self.storage.acquire_lock(holder=actor)
        try:
            target_id = proposal.target_card_id
            if not self.storage.card_exists(target_id):
                raise StorageInconsistentError(f"Target card '{target_id}' does not exist in storage.")
            target_card = self.storage.read_card(target_id)
            if target_card.status != CardStatus.ACTIVE:
                raise ConcurrencyConflictError(
                    f"Cannot supersede card '{target_id}': status is '{target_card.status.value}', expected active."
                )
            if target_card.revision != proposal.expected_revision:
                raise ConcurrencyConflictError(
                    f"Concurrent edit detected during commit on {target_id}: expected r{proposal.expected_revision}, got r{target_card.revision}"
                )

            if self.storage.card_exists(new_card.id):
                raise ConcurrencyConflictError(
                    f"Card ID '{new_card.id}' already exists in storage; cannot overwrite during supersede."
                )

            tx_id = f"tx-{uuid.uuid4().hex[:8]}"
            pre_existing = [
                self.storage.card_path(target_id),
                self.storage.history_path(target_id),
                self.storage.index_file,
            ]
            new_files = [
                self.storage.card_path(new_card.id),
                self.storage.history_path(new_card.id),
            ]
            self.storage.begin_transaction(tx_id, "supersede", pre_existing, new_files)

            # Update target card
            old_revision = target_card.revision
            target_card.status = CardStatus.SUPERSEDED
            target_card.superseded_by = new_card.id
            target_card.revision += 1
            target_card.updated_at = datetime.now(timezone.utc).isoformat()

            # Save both
            self.storage.write_card(new_card)
            self.storage.write_card(target_card)

            # Event for target card
            evt_target = HistoryEvent(
                event_id=f"evt-{uuid.uuid4().hex[:8]}",
                card_id=target_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                event_type="superseded",
                actor=actor,
                revision=target_card.revision,
                previous_revision=old_revision,
                reason=f"Superseded by {new_card.id}: {proposal.reason}",
                diff_summary={"superseded_by": new_card.id, "status": CardStatus.SUPERSEDED.value},
            )
            self.storage.append_history(evt_target)

            # Event for new card
            evt_new = HistoryEvent(
                event_id=f"evt-{uuid.uuid4().hex[:8]}",
                card_id=new_card.id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                event_type="create",
                actor=actor,
                revision=new_card.revision,
                reason=f"Created to supersede {target_id}: {proposal.reason}",
                diff_summary={"supersedes": target_id, "title": new_card.title},
            )
            self.storage.append_history(evt_new)

            self.storage.rebuild_index()
            self.storage.commit_transaction()
            return new_card, target_card
        finally:
            self.storage.release_lock()

    def recover_transaction(self) -> Dict[str, Any]:
        """Explicitly recover/rollback an interrupted transaction.
        
        Refuses to delete a live process's lockfile or rollback another writer's open transaction.
        """
        if fcntl is None:
            raise ConcurrentWriterLockError("Safe recovery locking is unavailable on this platform.")
        guard_path = self.storage.root_dir / ".recovery.guard"
        if guard_path.is_symlink():
            raise ConcurrentWriterLockError("Symlinked recovery guard requires manual review.")
        fd = os.open(guard_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ConcurrentWriterLockError("Another recovery is active; retry later.") from exc
            try:
                if self.storage.lock_file.is_symlink():
                    raise ConcurrentWriterLockError("Symlinked writer lock requires manual review.")
                if self.storage.lock_file.is_file():
                    try:
                        data = json.loads(self.storage.lock_file.read_text(encoding="utf-8"))
                        owner_pid = data.get("pid")
                        if type(owner_pid) is not int or owner_pid <= 0:
                            raise ConcurrentWriterLockError("Invalid lock owner; recovery refused.")
                        if owner_pid == os.getpid():
                            raise ConcurrentWriterLockError("Lock belongs to this active process; recovery refused.")
                        try:
                            os.kill(owner_pid, 0)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            raise ConcurrentWriterLockError("Cannot verify lock owner; recovery refused.") from exc
                        else:
                            raise ConcurrentWriterLockError("Cannot recover: lock is actively held by running process.")
                    except (json.JSONDecodeError, OSError) as exc:
                        raise ConcurrentWriterLockError("Cannot inspect lock owner; recovery refused.") from exc
                    self.storage.release_lock(force=True)
                # If a normal writer wins after stale-lock removal, this fails closed.
                self.storage.acquire_lock(holder="recovery")
                try:
                    return self.storage.rollback_transaction()
                finally:
                    self.storage.release_lock()
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def check_integrity(self) -> Dict[str, Any]:
        """Perform full structural and relational validation of the memory store."""
        errors = []
        warnings = []

        if not self.storage.is_initialized():
            return {
                "valid": False,
                "errors": ["Storage directory is not initialized."],
                "warnings": [],
                "card_count": 0,
            }

        # Check for uncommitted transaction or active write lock
        uncommitted = self.storage.has_uncommitted_transaction()
        if uncommitted:
            errors.append(
                f"Storage contains unrecovered partial write state / interrupted transaction: {uncommitted.get('tx_id')}"
            )

        if self.storage.lock_file.is_file():
            warnings.append(f"Storage lock file is present at {self.storage.lock_file}")

        # Validate card files on disk directly
        cards = []
        pattern = re.compile(r"^okf-\d+$")
        for path in sorted(self.storage.cards_dir.glob("*.md")):
            file_stem = path.stem
            if not pattern.match(file_stem):
                errors.append(f"Invalid card file name '{path.name}': ID format must match 'okf-XXXX'")
            try:
                card = MemoryCard.parse_markdown(path.read_text(encoding="utf-8"))
                cards.append(card)
            except Exception as e:
                errors.append(f"Failed to parse card file '{path.name}': {e}")

        card_map = {c.id: c for c in cards}

        for card in cards:
            # Check ID
            if not card.id or not re.match(r"^okf-\d+$", card.id):
                errors.append(f"Invalid card ID format: '{card.id}'")

            # Check update time
            if not card.updated_at:
                errors.append(f"Card {card.id} missing updated_at timestamp.")

            # Check sources
            if not card.source_refs:
                warnings.append(f"Card {card.id} has no source references.")
            for s in card.source_refs:
                if s.verification_state == SourceVerificationState.UNVERIFIED:
                    warnings.append(f"Card {card.id} has unverified source: {s.ref_id}")

            # Check supersedes links
            if card.supersedes:
                if card.supersedes not in card_map:
                    errors.append(f"Card {card.id} supersedes nonexistent card {card.supersedes}")
                else:
                    target = card_map[card.supersedes]
                    if target.superseded_by != card.id:
                        errors.append(f"Asymmetric supersedes link: {card.id} supersedes {card.supersedes}, but {card.supersedes}.superseded_by is '{target.superseded_by}'")
                    if target.status != CardStatus.SUPERSEDED:
                        errors.append(f"Card {card.supersedes} was superseded by {card.id} but status is '{target.status.value}'")

            # Check superseded_by links
            if card.superseded_by:
                if card.superseded_by not in card_map:
                    errors.append(f"Card {card.id} superseded_by nonexistent card {card.superseded_by}")
                if card.status != CardStatus.SUPERSEDED:
                    errors.append(f"Card {card.id} has superseded_by link but status is '{card.status.value}'")

            # Check history log
            hist = self.storage.read_history(card.id)
            if not hist:
                warnings.append(f"Card {card.id} has no recorded history events.")

        return {
            "valid": len(errors) == 0,
            "card_count": len(cards),
            "errors": errors,
            "warnings": warnings,
        }
