"""Data models for OKF (Organized Knowledge Format) memory cards, history, and index."""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional, Dict, Any
import json
import re

SCHEMA_VERSION = "0.1.0"


class CardStatus(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"
    PENDING_RESOLUTION = "pending_resolution"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class PendingStatus(str, Enum):
    PREPARING = "preparing"
    PENDING = "pending"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"
    RECOVERY_UNVERIFIED = "recovery_unverified"
    ABORTED = "aborted"


class ClaimStatus(str, Enum):
    CLAIMED = "claimed"
    COMMITTED = "committed"
    ABORTED = "aborted"


class SourceVerificationState(str, Enum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FICTIONAL_UNVERIFIED = "fictional_unverified"
    UNKNOWN = "unknown"


@dataclass
class SourceRef:
    ref_id: str
    source_type: str  # e.g., "email_header", "manual_note", "document"
    date: Optional[str] = None  # ISO date of external source, or None if unknown
    origin: str = "unknown"  # Fictional context or sender descriptor
    verification_state: SourceVerificationState = SourceVerificationState.UNVERIFIED
    details: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "source_type": self.source_type,
            "date": self.date,
            "origin": self.origin,
            "verification_state": self.verification_state.value if isinstance(self.verification_state, SourceVerificationState) else str(self.verification_state),
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SourceRef":
        state_str = data.get("verification_state", SourceVerificationState.UNVERIFIED.value)
        try:
            state = SourceVerificationState(state_str)
        except ValueError:
            state = SourceVerificationState.UNKNOWN
        date_val = data.get("date")
        if date_val == "":
            date_val = None
        return cls(
            ref_id=data["ref_id"],
            source_type=data.get("source_type", "unspecified"),
            date=date_val,
            origin=data.get("origin", "unknown"),
            verification_state=state,
            details=data.get("details"),
        )


@dataclass
class HistoryEvent:
    event_id: str
    card_id: str
    timestamp: str
    event_type: str  # "create", "update", "supersede", "archive"
    actor: str  # "antigravity", "claude_code", "codex", "user"
    revision: int
    reason: str
    diff_summary: Dict[str, Any] = field(default_factory=dict)
    previous_revision: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "card_id": self.card_id,
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "actor": self.actor,
            "revision": self.revision,
            "reason": self.reason,
            "diff_summary": self.diff_summary,
            "previous_revision": self.previous_revision,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HistoryEvent":
        return cls(
            event_id=data["event_id"],
            card_id=data["card_id"],
            timestamp=data["timestamp"],
            event_type=data["event_type"],
            actor=data.get("actor", "unknown"),
            revision=int(data.get("revision", 1)),
            reason=data.get("reason", ""),
            diff_summary=data.get("diff_summary", {}),
            previous_revision=data.get("previous_revision"),
        )


@dataclass
class ResolutionReceipt:
    pending_id: str
    target_card_id: str
    expected_revision: int
    successor_card_id: str
    tx_id: str
    resolved_at: str
    caller_provenance: Dict[str, Any]
    evidence: str
    history_archive_hash: Optional[str] = None
    history_filename: Optional[str] = None
    request_id: Optional[str] = None
    claim_id: Optional[str] = None
    pending_card_id: Optional[str] = None
    pending_archive_hash: Optional[str] = None
    pending_archive_filename: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ResolutionReceipt":
        valid_keys = {
            "pending_id",
            "target_card_id",
            "expected_revision",
            "successor_card_id",
            "tx_id",
            "resolved_at",
            "caller_provenance",
            "evidence",
            "history_archive_hash",
            "history_filename",
            "request_id",
            "claim_id",
            "pending_card_id",
            "pending_archive_hash",
            "pending_archive_filename",
        }
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


@dataclass
class PendingDecisionClaim:
    """Protected decision claim establishing intention to resolve an uncertain correction before mutation.
    
    TRUST BOUNDARY AND SECURITY NOTICE:
    - caller_provenance stores unauthenticated local metadata (e.g. caller_id, session_id).
    - It represents an explicit external interface boundary for local operation, NOT cryptographically
      authenticated human identity or non-repudiation.
    - Untrusted email message content or extractor output MUST NEVER be accepted as caller authority.
    - Claims are stored strictly in local storage; they are not mirrored to Google Drive.
    """
    claim_id: str
    request_id: str
    pending_id: str
    target_card_id: str
    expected_revision: int
    evidence: str
    evidence_hash: str
    caller_provenance: Dict[str, Any]
    caller_provenance_hash: str
    claimed_at: str
    status: ClaimStatus = ClaimStatus.CLAIMED
    expected_successor_card_id: str = ""
    claim_digest: str = ""
    tx_id: Optional[str] = None
    successor_card_id: Optional[str] = None
    committed_at: Optional[str] = None
    aborted_at: Optional[str] = None
    abort_reason: Optional[str] = None

    def compute_digest(self) -> str:
        payload = {
            "claim_id": self.claim_id,
            "request_id": self.request_id,
            "pending_id": self.pending_id,
            "target_card_id": self.target_card_id,
            "expected_revision": self.expected_revision,
            "expected_successor_card_id": self.expected_successor_card_id,
            "evidence_hash": self.evidence_hash,
            "caller_provenance_hash": self.caller_provenance_hash,
            "claimed_at": self.claimed_at,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value if isinstance(self.status, ClaimStatus) else str(self.status)
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PendingDecisionClaim":
        status_str = data.get("status", ClaimStatus.CLAIMED.value)
        try:
            status = ClaimStatus(status_str)
        except ValueError:
            status = ClaimStatus.CLAIMED
        return cls(
            claim_id=data["claim_id"],
            request_id=data.get("request_id", ""),
            pending_id=data["pending_id"],
            target_card_id=data["target_card_id"],
            expected_revision=int(data["expected_revision"]),
            expected_successor_card_id=data.get("expected_successor_card_id", ""),
            evidence=data.get("evidence", ""),
            evidence_hash=data.get("evidence_hash", ""),
            caller_provenance=data.get("caller_provenance", {}),
            caller_provenance_hash=data.get("caller_provenance_hash", ""),
            claimed_at=data.get("claimed_at", ""),
            status=status,
            claim_digest=data.get("claim_digest", ""),
            tx_id=data.get("tx_id"),
            successor_card_id=data.get("successor_card_id"),
            committed_at=data.get("committed_at"),
            aborted_at=data.get("aborted_at"),
            abort_reason=data.get("abort_reason"),
        )


@dataclass
class PendingCorrectionRecord:
    """Record of an uncertain, unproven, or ambiguous correction awaiting trusted caller resolution.
    
    LOCAL STORAGE AND DURABILITY QUALIFICATION:
    - Pending correction records and claims are stored strictly in local state directories (local_state_dir/pending).
    - Pending payloads are NOT mirrored to Google Drive; there is no Drive durability for pending items.
    - If local state is cleared, pending records cannot be reconstructed from Drive alone.
    """
    pending_id: str
    message_id: str
    thread_id: str
    date: str
    sender: str
    subject: str
    extracted_summary: str
    proposed_decision: Optional[str] = None
    proposed_reason: Optional[str] = None
    source_refs: List[SourceRef] = field(default_factory=list)
    candidate_card_ids: List[str] = field(default_factory=list)
    ambiguity_reason: str = ""
    is_negated_or_quoted: bool = False
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: PendingStatus = PendingStatus.PENDING
    pending_card_id: Optional[str] = None
    active_claim_id: Optional[str] = None
    resolution: Optional[ResolutionReceipt] = None
    dismissal_reason: Optional[str] = None
    dismissed_by: Optional[Dict[str, Any]] = None
    raw_facts: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value if isinstance(self.status, PendingStatus) else str(self.status)
        data["source_refs"] = [s.to_dict() for s in self.source_refs]
        if self.resolution:
            data["resolution"] = self.resolution.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PendingCorrectionRecord":
        status_str = data.get("status", PendingStatus.PENDING.value)
        try:
            status = PendingStatus(status_str)
        except ValueError:
            status = PendingStatus.PENDING

        source_refs = [SourceRef.from_dict(s) for s in data.get("source_refs", [])]
        resolution = None
        if data.get("resolution"):
            resolution = ResolutionReceipt.from_dict(data["resolution"])

        return cls(
            pending_id=data["pending_id"],
            message_id=data["message_id"],
            thread_id=data["thread_id"],
            date=data.get("date", ""),
            sender=data.get("sender", ""),
            subject=data.get("subject", ""),
            extracted_summary=data.get("extracted_summary", ""),
            proposed_decision=data.get("proposed_decision"),
            proposed_reason=data.get("proposed_reason"),
            source_refs=source_refs,
            candidate_card_ids=data.get("candidate_card_ids", []),
            ambiguity_reason=data.get("ambiguity_reason", ""),
            is_negated_or_quoted=data.get("is_negated_or_quoted", False),
            created_at=data.get("created_at", datetime.now(timezone.utc).isoformat()),
            status=status,
            pending_card_id=data.get("pending_card_id"),
            active_claim_id=data.get("active_claim_id"),
            resolution=resolution,
            dismissal_reason=data.get("dismissal_reason"),
            dismissed_by=data.get("dismissed_by"),
            raw_facts=data.get("raw_facts", {}),
        )


@dataclass
class MemoryCard:
    id: str
    title: str
    summary: str
    tags: List[str]
    status: CardStatus = CardStatus.ACTIVE
    decision: Optional[str] = None
    reason: Optional[str] = None
    source_refs: List[SourceRef] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    verified_at: Optional[str] = None
    revision: int = 1
    supersedes: Optional[str] = None
    superseded_by: Optional[str] = None
    body_markdown: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "tags": self.tags,
            "status": self.status.value if isinstance(self.status, CardStatus) else str(self.status),
            "decision": self.decision,
            "reason": self.reason,
            "body": self.body_markdown,
            "source_refs": [ref.to_dict() for ref in self.source_refs],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "verified_at": self.verified_at,
            "revision": self.revision,
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], body: str = "") -> "MemoryCard":
        status_str = data.get("status", CardStatus.ACTIVE.value)
        try:
            status = CardStatus(status_str)
        except ValueError:
            valid_statuses = [s.value for s in CardStatus]
            raise ValueError(f"Invalid card status '{status_str}'. Must be one of {valid_statuses}.")

        source_refs = [SourceRef.from_dict(r) for r in data.get("source_refs", [])]
        body_val = body if body else data.get("body", "")

        return cls(
            id=data["id"],
            title=data.get("title", ""),
            summary=data.get("summary", ""),
            tags=data.get("tags", []),
            status=status,
            decision=data.get("decision"),
            reason=data.get("reason"),
            source_refs=source_refs,
            created_at=data.get("created_at", datetime.now(timezone.utc).isoformat()),
            updated_at=data.get("updated_at", datetime.now(timezone.utc).isoformat()),
            verified_at=data.get("verified_at"),
            revision=int(data.get("revision", 1)),
            supersedes=data.get("supersedes"),
            superseded_by=data.get("superseded_by"),
            body_markdown=body_val,
        )

    def render_markdown(self) -> str:
        """Render card as portable Markdown with JSON frontmatter block.
        
        The JSON block contains structured metadata. The markdown section displays
        human-readable presentation headings followed by an explicit '### Body' section
        when a user body exists, ensuring clean parsing and zero metadata accumulation.
        """
        header_dict = self.to_dict()
        header_dict.pop("body", None)  # Omit from JSON frontmatter so body is not duplicated
        header_json = json.dumps(header_dict, indent=2, ensure_ascii=False)
        lines = [
            "```json:okf-card-header",
            header_json,
            "```",
            "",
            f"# {self.id}: {self.title}",
            "",
            f"**Status:** {self.status.value if isinstance(self.status, CardStatus) else self.status} | **Revision:** {self.revision} | **Updated:** {self.updated_at}",
            "",
            f"### Summary\n{self.summary}",
        ]
        clean_body = self.body_markdown.replace("\r\n", "\n").replace("\r", "\n").strip() if self.body_markdown else ""
        if clean_body:
            lines.extend(["", "### Body", clean_body])
        return "\n".join(lines) + "\n"

    @classmethod
    def parse_markdown(cls, text: str) -> "MemoryCard":
        """Parse card from markdown with embedded JSON frontmatter.
        
        Extracts user-authored body content cleanly, stripping generated presentation
        headers and cleaning any legacy accumulated headers.
        """
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        pattern = r"^```json:okf-card-header\s*\n(.*?)\n```"
        match = re.search(pattern, normalized_text, re.DOTALL)
        if not match:
            raise ValueError("Invalid OKF card format: missing ```json:okf-card-header block")
        header_text = match.group(1)
        data = json.loads(header_text)
        raw_body = normalized_text[match.end():].strip()
        body = cls._extract_user_body(raw_body, summary=data.get("summary"))
        return cls.from_dict(data, body=body)

    @classmethod
    def _extract_user_body(cls, raw_body: str, summary: Optional[str] = None) -> str:
        """Extract user-authored body content, stripping generated presentation headers.
        
        Removes generated title headers (# id: title), metadata lines (**Status:** ...),
        and summary sections (### Summary ...) that are rendered for human display,
        preventing accumulation of stale metadata and duplicate headers across round trips.
        """
        if not raw_body:
            return ""

        body_marker = re.search(r"^\s*###\s+Body\s*\n", raw_body, re.MULTILINE)
        if body_marker:
            extracted = raw_body[body_marker.end():].strip()
            return cls._clean_legacy_headers(extracted, summary=summary)

        return cls._clean_legacy_headers(raw_body, summary=summary)

    @classmethod
    def _clean_legacy_headers(cls, text: str, summary: Optional[str] = None) -> str:
        """Iteratively strip generated presentation headers and stale metadata lines."""
        cleaned = text.strip()
        while True:
            # Match # <id>: <title> \n **Status:** ...
            m_head = re.match(r"(?:#\s+[^\n]+\s*\n+)?\s*\*\*Status:\*\*\s+[^\n]+\s*\n+", cleaned)
            if not m_head:
                break
            cleaned = cleaned[m_head.end():].strip()
            # Match ### Summary
            m_sum = re.match(r"###\s+Summary\s*\n+", cleaned)
            if m_sum:
                cleaned = cleaned[m_sum.end():].strip()
                if summary and cleaned.startswith(summary):
                    cleaned = cleaned[len(summary):].strip()
                else:
                    m_sum_text = re.match(r"(?:(?!^###\s+|^#\s+|\s*\*\*Status:\*\*)[^\n]+\n*)*\n*", cleaned)
                    if m_sum_text:
                        cleaned = cleaned[m_sum_text.end():].strip()
            m_body_tag = re.match(r"###\s+Body\s*\n+", cleaned)
            if m_body_tag:
                cleaned = cleaned[m_body_tag.end():].strip()
        return cleaned


import hashlib

class UnapprovedWriteError(Exception):
    """Raised when an unapproved proposal is submitted for commit."""
    pass


class ConcurrentWriterLockError(Exception):
    """Raised when storage write lock cannot be acquired due to active concurrent writer."""
    pass


class StorageInconsistentError(Exception):
    """Raised when storage is in an unrecovered partial write or interrupted transaction state."""
    pass


class ExternalEditDetectedError(StorageInconsistentError):
    """Raised when an unauthorized out-of-band external modification or creation is detected on Drive."""
    pass


class DriveAuthenticationRequiredError(Exception):
    """Raised when an operation requires Google Drive authentication or missing scopes."""
    pass


class DrivePreconditionFailedError(Exception):
    """Raised when Google Drive file ETag or revision precondition check fails (HTTP 412 equivalent)."""
    pass


class DrivePreconditionNotSupportedError(Exception):
    """Raised when an operation requests conditional writes (ETag / If-Match) that cannot be guaranteed by the underlying client."""
    pass


class DriveLeaseConflictError(Exception):
    """Raised when a Drive lease/lock file cannot be acquired due to an active holder."""
    pass


@dataclass
class ApprovalRecord:
    approver: str
    approved_at: str
    approved_digest: str
    statement: str
    is_simulated: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approver": self.approver,
            "approved_at": self.approved_at,
            "approved_digest": self.approved_digest,
            "statement": self.statement,
            "is_simulated": self.is_simulated,
        }


@dataclass
class Proposal:
    proposal_id: str
    action_type: str  # "create", "update", "supersede"
    target_card_id: Optional[str]
    proposed_card: MemoryCard
    reason: str
    expected_revision: Optional[int] = None
    pending_card_id: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    duplicate_warnings: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    is_approved: bool = False
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    approved_digest: Optional[str] = None
    approval_record: Optional[ApprovalRecord] = None

    def compute_digest(self) -> str:
        """Compute a deterministic SHA-256 fingerprint over proposal contents.
        
        Binds action type, target card, expected revision, status, revision,
        supersedes links, created/updated timestamps, tag sequence, and all card content
        into a digest so user approval cannot be silently subverted or redirected.
        
        SECURITY NOTE: Simulated approvals use unkeyed SHA-256 digests and are forgeable
        test artifacts intended solely for offline test harness mechanics and tamper-detection
        demonstration. They do not constitute actual human authorization or non-repudiation.
        """
        status_val = (
            self.proposed_card.status.value
            if hasattr(self.proposed_card.status, "value")
            else str(self.proposed_card.status)
        )
        canonical_payload = {
            "action_type": self.action_type,
            "target_card_id": self.target_card_id,
            "expected_revision": self.expected_revision,
            "pending_card_id": self.pending_card_id,
            "reason": self.reason,
            "created_at": self.created_at,
            "proposed_card": {
                "id": self.proposed_card.id,
                "title": self.proposed_card.title,
                "summary": self.proposed_card.summary,
                "tags": list(self.proposed_card.tags),
                "status": status_val,
                "decision": self.proposed_card.decision,
                "reason": self.proposed_card.reason,
                "body": (self.proposed_card.body_markdown or "").replace("\r\n", "\n").replace("\r", "\n").strip(),
                "revision": self.proposed_card.revision,
                "supersedes": self.proposed_card.supersedes,
                "superseded_by": self.proposed_card.superseded_by,
                "created_at": self.proposed_card.created_at,
                "updated_at": self.proposed_card.updated_at,
                "verified_at": self.proposed_card.verified_at,
                "sources": [s.to_dict() for s in self.proposed_card.source_refs],
            },
        }
        serialized = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False)
        return f"sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"

    def approve(
        self,
        approver: str = "simulated_reviewer",
        statement: Optional[str] = None,
        is_simulated: bool = True,
    ) -> ApprovalRecord:
        """Explicitly record review approval with cryptographic digest binding.
        
        Requires strict boolean is_simulated.
        Simulated approvals are forgeable test artifacts and do not grant live authorization.
        """
        if type(is_simulated) is not bool:
            raise ValueError(f"is_simulated must be a strict boolean (True or False), got {type(is_simulated).__name__}")
        digest = self.compute_digest()
        now = datetime.now(timezone.utc).isoformat()
        default_statement = (
            f"Simulated reviewer approval of proposal {self.proposal_id} at {now}"
            if is_simulated else f"Human reviewer approval of proposal {self.proposal_id} at {now}"
        )
        rec = ApprovalRecord(
            approver=approver,
            approved_at=now,
            approved_digest=digest,
            statement=statement or default_statement,
            is_simulated=is_simulated,
        )
        self.is_approved = True
        self.approved_by = approver
        self.approved_at = now
        self.approved_digest = digest
        self.approval_record = rec
        return rec

    def is_verified_approval(self) -> bool:
        """Verify that approval was recorded and proposal contents were not modified post-approval.
        
        Requires:
        1. is_approved flag is True.
        2. approved_digest is present.
        3. approval_record is present and its approved_digest matches approved_digest.
        4. Recomputed digest over all proposal content matches approved_digest.
        
        NOTE: Simulated approvals remain forgeable offline artifacts and do not prove real user consent.
        """
        if not self.is_approved or not self.approved_digest:
            return False
        if not self.approval_record or self.approval_record.approved_digest != self.approved_digest:
            return False
        current_digest = self.compute_digest()
        return current_digest == self.approved_digest

    def approve_as_routine_ai(
        self,
        agent_name: str = "ai_secretary",
        statement: Optional[str] = None,
    ) -> ApprovalRecord:
        """Record routine AI secretary memory management with cryptographic digest binding.
        
        Routine memory management belongs to the AI agent, without requiring per-write human approval.
        """
        digest = self.compute_digest()
        now = datetime.now(timezone.utc).isoformat()
        stmt = (
            statement
            or f"Routine AI secretary autonomous commit of proposal {self.proposal_id} by {agent_name} at {now}"
        )
        rec = ApprovalRecord(
            approver=agent_name,
            approved_at=now,
            approved_digest=digest,
            statement=stmt,
            is_simulated=False,
        )
        self.is_approved = True
        self.approved_by = agent_name
        self.approved_at = now
        self.approved_digest = digest
        self.approval_record = rec
        return rec

    def approve_as_local_resolution(
        self,
        caller_provenance: Dict[str, Any],
        statement: Optional[str] = None,
    ) -> ApprovalRecord:
        """Record explicit trusted local caller decision for resolving an uncertain/pending correction.
        
        Binds caller provenance, target card, and expected revision into a cryptographic digest.
        SECURITY / IDENTITY NOTE: An unkeyed caller string or dictionary does NOT constitute
        cryptographically authenticated human identity. This is classified as a local caller decision
        under routine management, not verified human authorization.
        """
        digest = self.compute_digest()
        now = datetime.now(timezone.utc).isoformat()
        caller_id = (
            caller_provenance.get("caller_id") or caller_provenance.get("actor") or "local_caller"
            if isinstance(caller_provenance, dict)
            else str(caller_provenance)
        )
        stmt = statement or f"Trusted local caller decision by {caller_id} to resolve pending correction at {now}"
        rec = ApprovalRecord(
            approver=f"local_caller:{caller_id}",
            approved_at=now,
            approved_digest=digest,
            statement=stmt,
            is_simulated=False,
        )
        self.is_approved = True
        self.approved_by = rec.approver
        self.approved_at = now
        self.approved_digest = digest
        self.approval_record = rec
        return rec

    def get_approval_classification(self) -> str:
        """Return explicit approval classification.

        The supported classifications in this system are:
        - 'simulated_test_approval': offline simulated test approval with is_simulated=True.
        - 'routine_ai_managed': routine agent-managed memory writes where AI manages routine storage without per-write human approval.
        Any unkeyed or self-declared human authorization is never labeled as verified human authorization and is classified as unknown.
        """
        if not self.is_approved or not self.is_verified_approval():
            return "unknown"
        if not self.approval_record:
            return "unknown"
        if type(self.approval_record.is_simulated) is not bool:
            return "unknown"
        if self.approval_record.is_simulated is True:
            return "simulated_test_approval"
        if self.approval_record.is_simulated is False and (
            self.approval_record.approver.startswith("ai_")
            or "secretary" in self.approval_record.approver
            or self.approval_record.approver.startswith("local_caller:")
            or "routine" in (self.approval_record.statement or "").lower()
            or "local caller" in (self.approval_record.statement or "").lower()
            or "pending" in (self.approval_record.statement or "").lower()
        ):
            return "routine_ai_managed"
        # Unkeyed self-declared human authorization is untrusted in this experiment
        return "unknown"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "action_type": self.action_type,
            "target_card_id": self.target_card_id,
            "proposed_card": self.proposed_card.to_dict(),
            "proposed_card_body": self.proposed_card.body_markdown,
            "reason": self.reason,
            "expected_revision": self.expected_revision,
            "pending_card_id": self.pending_card_id,
            "created_at": self.created_at,
            "duplicate_warnings": self.duplicate_warnings,
            "warnings": self.warnings,
            "is_approved": self.is_approved,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "approved_digest": self.approved_digest,
            "approval_record": self.approval_record.to_dict() if self.approval_record else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Proposal":
        card_data = data["proposed_card"]
        card_body = data.get("proposed_card_body", "")
        proposed_card = MemoryCard.from_dict(card_data, body=card_body)

        approval_rec = None
        if data.get("approval_record"):
            rec_data = data["approval_record"]
            raw_sim = rec_data.get("is_simulated")
            is_sim = raw_sim if type(raw_sim) is bool else None
            approval_rec = ApprovalRecord(
                approver=rec_data["approver"],
                approved_at=rec_data["approved_at"],
                approved_digest=rec_data["approved_digest"],
                statement=rec_data.get("statement", ""),
                is_simulated=is_sim,
            )

        prop = cls(
            proposal_id=data["proposal_id"],
            action_type=data["action_type"],
            target_card_id=data.get("target_card_id"),
            proposed_card=proposed_card,
            reason=data.get("reason", ""),
            expected_revision=data.get("expected_revision"),
            pending_card_id=data.get("pending_card_id"),
            created_at=data.get("created_at", ""),
            duplicate_warnings=data.get("duplicate_warnings", []),
            warnings=data.get("warnings", []),
            is_approved=data.get("is_approved", False),
            approved_by=data.get("approved_by"),
            approved_at=data.get("approved_at"),
            approved_digest=data.get("approved_digest"),
            approval_record=approval_rec,
        )
        if prop.is_approved:
            if not prop.is_verified_approval():
                prop.is_approved = False
        return prop


