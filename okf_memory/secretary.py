"""AI Secretary implementation for small-business correspondence memory.

Operates over user-selected lookback windows from fictional mailbox fixtures,
manages routine memory writes autonomously (without per-write human approval)
using the underlying OKF / SingleMacDriveAuthority architecture, provides
source-linked recall, maintains correction provenance with supersession links,
surfaces urgent matters for user review without sending email, and enforces
strict privacy exclusions.
"""

from typing import Dict, Any, List, Optional, Tuple, Set
from datetime import datetime, timezone
import re
import uuid
import json
import hashlib

from .models import (
    MemoryCard,
    CardStatus,
    PendingStatus,
    ClaimStatus,
    PendingCorrectionRecord,
    PendingDecisionClaim,
    ResolutionReceipt,
    SourceRef,
    SourceVerificationState,
    Proposal,
    StorageInconsistentError,
    ConcurrentWriterLockError,
)
from .authority import SingleMacDriveAuthority
from .drive_adapter import MockDriveAdapter, BoundedGWSDriveAdapter
from .mailbox import FictionalMailbox, FictionalEmailMessage
from .extractor import (
    EmailExtractionInterface,
    RuleBasedEmailExtractor,
    ExtractedEmailFacts,
    DOMAIN_PATTERNS,
)


class AISecretary:
    """Practical AI Secretary memory manager for small-business correspondence."""

    def __init__(
        self,
        authority: SingleMacDriveAuthority,
        agent_name: str = "ai_secretary",
        extractor: Optional[EmailExtractionInterface] = None,
        persist_full_body: bool = False,
    ):
        self.authority = authority
        self.agent_name = agent_name
        self.extractor = extractor or RuleBasedEmailExtractor()
        self.persist_full_body = persist_full_body

        # Determine and record explicit storage backend (never conflate mock with real Drive)
        if isinstance(self.authority.adapter, MockDriveAdapter):
            self.storage_backend = "mock_drive_memory"
            self.storage_disclosure = (
                "Storage operated in local simulated mock memory (MockDriveAdapter). "
                "No real Google Drive mutations occurred."
            )
        elif isinstance(self.authority.adapter, BoundedGWSDriveAdapter):
            self.storage_backend = "bounded_gws_drive"
            self.storage_disclosure = (
                "Storage operated via BoundedGWSDriveAdapter in authorized showcase Drive subfolder."
            )
        else:
            self.storage_backend = "custom_drive_adapter"
            self.storage_disclosure = (
                f"Storage operated via {type(self.authority.adapter).__name__}."
            )

        self._id_counter = 0

    def _generate_card_id(self) -> str:
        """Generate next card ID, ensuring no collision with existing active cards."""
        active_snap = self.authority.get_active_snapshot()
        existing_ids = set(active_snap.get("cards", {}).keys()) if active_snap else set()

        max_id = self._id_counter
        for cid in existing_ids:
            m = re.match(r"^okf-(\d+)$", cid)
            if m:
                num = int(m.group(1))
                if num > max_id:
                    max_id = num
        self._id_counter = max_id

        while True:
            self._id_counter += 1
            cid = f"okf-{self._id_counter:04d}"
            if cid not in existing_ids:
                return cid

    def _get_already_recorded_sources(self) -> Set[str]:
        """Scan active snapshot and durable cards to retrieve all already ingested source ref IDs.
        
        FAIL CLOSED: Any read exception fails closed immediately before write operations.
        """
        recorded = set()
        active_snap = self.authority.get_active_snapshot()
        if not active_snap:
            return recorded

        for cid in active_snap.get("cards", {}).keys():
            try:
                card_read = self.authority.read_card_with_provenance(cid)
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: unable to read existing card '{cid}' to verify source idempotency. "
                    f"Failing closed before writes. Cause: {err}"
                ) from err
            card_dict = card_read.get("card", {})
            for sref in card_dict.get("source_refs", []):
                ref_id = sref.get("ref_id")
                if ref_id:
                    recorded.add(ref_id)

        # Reconcile any pending cards in authoritative storage that lack local records
        if hasattr(self, "reconcile_pending_records_from_storage"):
            self.reconcile_pending_records_from_storage()

        if hasattr(self.authority, "list_pending_records"):
            try:
                for prec in self.authority.list_pending_records():
                    # Only verified committed records contribute to source suppression;
                    # PREPARING records (whose Drive transaction may not have committed)
                    # and ABORTED records do not suppress message re-ingestion.
                    if prec.status in (PendingStatus.PREPARING, PendingStatus.ABORTED):
                        continue
                    for sref in prec.source_refs:
                        if sref.ref_id:
                            recorded.add(sref.ref_id)
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: unable to read pending records to verify source idempotency. "
                    f"Failing closed before writes. Cause: {err}"
                ) from err

        return recorded

    def _infer_card_domain(self, card_dict: Dict[str, Any]) -> Optional[str]:
        """Infer topic domain of an existing memory card."""
        tags = set(card_dict.get("tags", []))
        if "contract" in tags or "retainer" in tags or "renewal" in tags:
            return "contract_retainer"
        if "hosting" in tags:
            return "server_hosting"
        if "logistics" in tags or "delivery" in tags:
            return "logistics_delivery"
        if "creative" in tags or "design" in tags:
            return "creative_design"
        if "meeting" in tags or "lunch" in tags:
            return "meeting_schedule"
        if "facilities" in tags or "parking" in tags:
            return "office_facilities"
        if "planning" in tags or "quarterly" in tags:
            return "quarterly_planning"

        card_text = f"{card_dict.get('title', '')} {card_dict.get('summary', '')} {card_dict.get('decision', '')}".lower()
        for domain, patterns in DOMAIN_PATTERNS.items():
            for pat in patterns:
                if re.search(pat, card_text, re.IGNORECASE):
                    return domain
        return None

    def _resolve_correction_target(
        self,
        facts: ExtractedEmailFacts,
        candidate_ids: List[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolve which card in candidate_ids is the unambiguous target of this correction.
        
        STRICT INTEGRITY INVARIANTS:
        1. Context Check First:
           Check negated, quoted, or questioning context BEFORE applying any target.
           If the message mentions correction in a negated, quoted, or questioning context,
           never supersede any card, even if an explicit target was provided.
        2. Trusted Structured Caller Target Only:
           Accept ONLY a validated explicit_predecessor_id supplied by a trusted structured caller
           (via facts.explicit_predecessor_id / updates_card_id).
           NEVER infer a target from matching domains, subject lines, senders, thread membership,
           token overlap, or single-candidate fallbacks.
        3. Predecessor Validation:
           The target card must exist, be present in candidate_ids (or active snapshot), and have
           status == CardStatus.ACTIVE.
           If the target is invalid, inactive, or already superseded, reject supersession.
           Fail closed (StorageInconsistentError) on read failure.
        4. Missing Target Preservation:
           If explicit_predecessor_id is missing, unproven, or invalid:
           Always preserve all prior cards without deactivation, and return an explicit
           ambiguity/uncertainty reason for disclosure.
        """
        # Step 1: Check Negated / Quoted / Questioning Context FIRST
        if getattr(facts, "is_negated_or_quoted", False):
            return None, (
                "Message mentions correction in a negated, quoted, or questioning context. "
                "Prior active cards preserved without deactivation."
            )

        # Step 2: Require a trusted explicit target card ID from trusted caller
        target_id = getattr(facts, "explicit_predecessor_id", None)
        if not target_id:
            return None, (
                "Ambiguous correction target: No trusted explicit predecessor card ID specified by structured caller. "
                "In accordance with strict integrity invariants, supersession cannot be inferred from "
                "same-thread membership, subject, sender, or domain matching. "
                "Predecessor cannot be selected unambiguously without risk of overwriting an unrelated fact. "
                "Prior active cards preserved without deactivation."
            )

        # Step 3: Validate the target card against candidate IDs in this thread
        if not candidate_ids or target_id not in candidate_ids:
            return None, (
                f"Specified target predecessor '{target_id}' is not an active card candidate in this thread. "
                "Prior active cards preserved without deactivation."
            )

        # Step 4: Read candidate card under fail-closed error handling
        try:
            cread = self.authority.read_card_with_provenance(target_id)
        except Exception as err:
            raise StorageInconsistentError(
                f"Integrity check failed: unable to read specified predecessor card '{target_id}'. "
                f"Failing closed before writes. Cause: {err}"
            ) from err

        cdict = cread.get("card", {})
        target_status = cdict.get("status")
        if target_status != CardStatus.ACTIVE.value:
            return None, (
                f"Specified predecessor card '{target_id}' is not active (status: {target_status}). "
                "Cannot supersede an inactive or already superseded card. Prior active cards preserved."
            )

        # All checks passed: trusted, validated, active predecessor confirmed
        return target_id, None

    def ingest_mailbox(
        self,
        mailbox: FictionalMailbox,
        lookback_days: int = 14,
        reference_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Ingest messages from a mailbox over a user-selected lookback window.
        
        Guarantees:
        1. Fail Closed on Read Failures: Read errors during idempotency checks or thread
           context resolution raise StorageInconsistentError before any writes.
        2. Idempotency: Messages whose message_id was previously recorded in memory
           are skipped without duplicating cards or history events.
        3. Body Privacy: Full email bodies are prohibited from persistence by default.
           Only structured extracted facts, context notes, and uncertainties are retained.
        4. Fictional Sources Marked Unverified: Fictional mailbox sources are labeled
           FICTIONAL_UNVERIFIED with verified_at=None.
        5. Safe Non-Ambiguous Supersession: When multiple active cards share a thread,
           ambiguous corrections never supersede an arbitrary card silently; existing
           records are preserved and uncertainties are exposed.
        6. Privacy Exclusion Minimization: The privacy audit retains only sanitized
           counts and category reasons, never message IDs, thread IDs, or subjects.
        """
        ref_time = reference_time or datetime.now(timezone.utc)
        if ref_time.tzinfo is None:
            ref_time = ref_time.replace(tzinfo=timezone.utc)

        # 1. Filter by lookback
        lookback_messages = mailbox.filter_by_lookback(lookback_days, reference_time=ref_time)

        # 2. Filter privacy safeguards (minimized audit)
        eligible_messages, privacy_skipped_audit = mailbox.apply_privacy_safeguards(lookback_messages)

        # 3. Check for existing source IDs to ensure idempotent re-ingestion (FAILS CLOSED)
        already_recorded_sources = self._get_already_recorded_sources()

        # Track thread_id -> list of active card IDs in that thread (FAILS CLOSED)
        thread_to_cards: Dict[str, List[str]] = {}
        active_snap = self.authority.get_active_snapshot()
        if active_snap:
            for cid, cinfo in active_snap.get("cards", {}).items():
                if cinfo.get("status") == CardStatus.ACTIVE.value:
                    try:
                        read_res = self.authority.read_card_with_provenance(cid)
                    except Exception as err:
                        raise StorageInconsistentError(
                            f"Integrity check failed: unable to read existing card '{cid}' to determine thread context. "
                            f"Failing closed before writes. Cause: {err}"
                        ) from err
                    card_dict = read_res["card"]
                    for t in card_dict.get("tags", []):
                        if t.startswith("thread:"):
                            th_id = t[len("thread:"):]
                            thread_to_cards.setdefault(th_id, []).append(cid)

        created_cards: List[Dict[str, Any]] = []
        superseded_cards: List[Dict[str, Any]] = []
        pending_corrections: List[Dict[str, Any]] = []
        already_ingested_skipped: List[str] = []

        # 4. Process eligible messages chronologically
        for msg in eligible_messages:
            # Idempotency check: skip if message already ingested into memory
            if msg.message_id in already_recorded_sources:
                already_ingested_skipped.append(msg.message_id)
                continue

            # Extract business context via extraction interface
            facts: ExtractedEmailFacts = self.extractor.extract_facts(
                message_id=msg.message_id,
                thread_id=msg.thread_id,
                sender=msg.sender,
                subject=msg.subject,
                date=msg.date,
                body=msg.body,
                labels=msg.labels,
                updates_card_id=getattr(msg, "updates_card_id", None),
            )
            # The extractor processes untrusted message text and cannot authorize a
            # target by returning an ID. This prototype accepts only the separate
            # structured fixture field; real-mail adapters must establish its trust
            # boundary before they can use this path.
            facts.explicit_predecessor_id = getattr(msg, "updates_card_id", None)

            # Accurately mark fictional source as unverified
            source_ref = SourceRef(
                ref_id=msg.message_id,
                source_type="gmail_message",
                date=msg.date,
                origin=msg.sender,
                verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                details=f"Subject: {msg.subject} | Thread: {msg.thread_id}",
            )

            tags = list(facts.tags)
            tags.append(f"thread:{msg.thread_id}")
            if "secretary" not in tags:
                tags.append("secretary")
            tags = sorted(list(set(tags)))

            # Prohibit persisting full bodies by default
            if self.persist_full_body:
                body_content = (
                    f"### Customer Message Context\n"
                    f"- **From:** {msg.sender}\n"
                    f"- **Date:** {msg.date}\n"
                    f"- **Subject:** {msg.subject}\n\n"
                    f"### Raw Body Context\n"
                    f"{msg.body.strip()}\n"
                )
            else:
                body_content = (
                    f"### Customer Message Summary\n"
                    f"- **From:** {msg.sender}\n"
                    f"- **Date:** {msg.date}\n"
                    f"- **Subject:** {msg.subject}\n\n"
                    f"### Extracted Facts\n"
                    f"- **Summary:** {facts.summary}\n"
                    f"- **Decision / Terms:** {facts.decision or 'No explicit formal decision recorded'}\n"
                    f"- **Reason / Rationale:** {facts.reason or 'Context from correspondence'}\n"
                )
                if facts.uncertainties:
                    body_content += f"\n### Disclosed Uncertainties\n" + "\n".join(f"- {u}" for u in facts.uncertainties) + "\n"

            # Check whether this message is a genuine correction/reschedule to an existing card
            pred_card_id = None
            ambiguity_reason = None
            if facts.is_correction:
                target_thread = facts.updates_thread_id or msg.thread_id
                candidates = thread_to_cards.get(target_thread, [])
                pred_card_id, ambiguity_reason = self._resolve_correction_target(facts, candidates)

            if pred_card_id:
                # SUPERSEDE existing card with updated facts (unambiguous target resolved)
                try:
                    pred_read = self.authority.read_card_with_provenance(pred_card_id)
                except Exception as err:
                    raise StorageInconsistentError(
                        f"Integrity check failed: unable to read predecessor card '{pred_card_id}' for supersession. "
                        f"Failing closed before writes. Cause: {err}"
                    ) from err
                pred_card_dict = pred_read["card"]
                pred_rev = pred_card_dict.get("revision", 1)
                pred_created_at = pred_card_dict.get("created_at", msg.date)

                succ_id = self._generate_card_id()
                succ_card = MemoryCard(
                    id=succ_id,
                    title=facts.title,
                    summary=facts.summary,
                    tags=tags,
                    status=CardStatus.ACTIVE,
                    decision=facts.decision or "Updated customer agreement",
                    reason=facts.reason or f"Updated via message {msg.message_id}",
                    source_refs=[source_ref],
                    created_at=pred_created_at,
                    updated_at=msg.date,
                    verified_at=None,  # Fictional source is unverified
                    revision=pred_rev + 1,
                    supersedes=pred_card_id,
                    body_markdown=body_content,
                )

                proposal = Proposal(
                    proposal_id=f"prop-sec-{uuid.uuid4().hex[:8]}",
                    action_type="supersede",
                    target_card_id=pred_card_id,
                    proposed_card=succ_card,
                    expected_revision=pred_rev,
                    reason=f"Routine update from customer correspondence ({msg.message_id})",
                )
                proposal.approve_as_routine_ai(
                    agent_name=self.agent_name,
                    statement=f"Routine AI secretary supersede of {pred_card_id} with {succ_id} from {msg.message_id}",
                )

                tx_res = self.authority.execute_transaction(proposal, actor=self.agent_name)
                # Replace pred_card_id with succ_id in thread_to_cards
                target_thread = facts.updates_thread_id or msg.thread_id
                if pred_card_id in thread_to_cards.get(target_thread, []):
                    thread_to_cards[target_thread].remove(pred_card_id)
                thread_to_cards.setdefault(target_thread, []).append(succ_id)

                already_recorded_sources.add(msg.message_id)
                superseded_cards.append({
                    "predecessor_id": pred_card_id,
                    "successor_id": succ_id,
                    "tx_id": tx_res["tx_id"],
                    "reason": proposal.reason,
                    "source_message_id": msg.message_id,
                })
            else:
                card_id = self._generate_card_id()
                target_thread = facts.updates_thread_id or msg.thread_id

                if facts.is_correction:
                    # UNRESOLVED CORRECTION: Must remain pending and NOT presented as an ordinary settled active fact
                    ambig_desc = ambiguity_reason or "Unresolved correction target"
                    if ambig_desc not in facts.uncertainties:
                        facts.uncertainties.append(ambig_desc)

                    body_content = (
                        f"### Customer Message Summary\n"
                        f"- **From:** {msg.sender}\n"
                        f"- **Date:** {msg.date}\n"
                        f"- **Subject:** {msg.subject}\n\n"
                        f"### Extracted Facts (PENDING RESOLUTION)\n"
                        f"- **Summary:** {facts.summary}\n"
                        f"- **Decision / Terms:** {facts.decision or 'No explicit formal decision recorded'}\n"
                        f"- **Reason / Rationale:** {facts.reason or 'Context from correspondence'}\n"
                    )
                    if facts.uncertainties:
                        body_content += f"\n### Disclosed Uncertainties\n" + "\n".join(f"- {u}" for u in facts.uncertainties) + "\n"

                    pending_id = f"pend-{uuid.uuid4().hex[:8]}"
                    candidates = list(thread_to_cards.get(target_thread, []))
                    is_neg_quoted = getattr(facts, "is_negated_or_quoted", False)

                    prec = PendingCorrectionRecord(
                        pending_id=pending_id,
                        message_id=msg.message_id,
                        thread_id=msg.thread_id,
                        date=msg.date,
                        sender=msg.sender,
                        subject=msg.subject,
                        extracted_summary=facts.summary,
                        proposed_decision=facts.decision,
                        proposed_reason=facts.reason,
                        source_refs=[source_ref],
                        candidate_card_ids=candidates,
                        ambiguity_reason=ambig_desc,
                        is_negated_or_quoted=is_neg_quoted,
                        created_at=datetime.now(timezone.utc).isoformat(),
                        status=PendingStatus.PREPARING,
                        pending_card_id=card_id,
                        raw_facts={
                            "title": facts.title,
                            "tags": tags,
                            "uncertainties": list(facts.uncertainties),
                        },
                    )

                    pending_tags = list(tags)
                    if f"pending:{pending_id}" not in pending_tags:
                        pending_tags.append(f"pending:{pending_id}")
                    for cand in candidates:
                        cand_tag = f"candidate:{cand}"
                        if cand_tag not in pending_tags:
                            pending_tags.append(cand_tag)
                    neg_tag = "negated_quoted:true" if is_neg_quoted else "negated_quoted:false"
                    if neg_tag not in pending_tags:
                        pending_tags.append(neg_tag)

                    pending_card = MemoryCard(
                        id=card_id,
                        title=facts.title,
                        summary=facts.summary,
                        tags=pending_tags,
                        status=CardStatus.PENDING_RESOLUTION,
                        decision=facts.decision or "Customer agreement (Pending Resolution)",
                        reason=f"Ambiguous correction target [pending:{pending_id}]: preserved all existing cards without supersession ({ambig_desc})",
                        source_refs=[source_ref],
                        created_at=msg.date,
                        updated_at=msg.date,
                        verified_at=None,
                        revision=1,
                        body_markdown=body_content,
                    )

                    proposal = Proposal(
                        proposal_id=f"prop-sec-{uuid.uuid4().hex[:8]}",
                        action_type="create",
                        target_card_id=None,
                        proposed_card=pending_card,
                        reason=f"Routine recording of pending correction ({pending_id}): {ambig_desc}",
                    )
                    proposal.approve_as_routine_ai(
                        agent_name=self.agent_name,
                        statement=f"Routine AI secretary recording of pending correction {pending_id} from {msg.message_id}",
                    )

                    # Durable pre-save in PREPARING status before executing transaction
                    # Never delete on exception: avoid any assumption that an exception proves rollback.
                    self.authority.save_pending_record(prec)
                    tx_res = self.authority.execute_transaction(proposal, actor=self.agent_name)

                    # On verified successful execution, promote from PREPARING to PENDING
                    prec.status = PendingStatus.PENDING
                    self.authority.save_pending_record(prec)

                    already_recorded_sources.add(msg.message_id)
                    pending_corrections.append(prec.to_dict())
                    created_cards.append({
                        "card_id": card_id,
                        "title": pending_card.title,
                        "status": CardStatus.PENDING_RESOLUTION.value,
                        "tx_id": tx_res["tx_id"],
                        "source_message_id": msg.message_id,
                        "ambiguity_disclosed": True,
                        "pending_id": pending_id,
                    })
                else:
                    # ROUTINE INITIAL NON-CORRECTION CARD: Active settled fact
                    card = MemoryCard(
                        id=card_id,
                        title=facts.title,
                        summary=facts.summary,
                        tags=tags,
                        status=CardStatus.ACTIVE,
                        decision=facts.decision or "Customer agreement",
                        reason=facts.reason or f"Extracted from {msg.message_id}",
                        source_refs=[source_ref],
                        created_at=msg.date,
                        updated_at=msg.date,
                        verified_at=None,  # Fictional source is unverified
                        revision=1,
                        body_markdown=body_content,
                    )

                    proposal = Proposal(
                        proposal_id=f"prop-sec-{uuid.uuid4().hex[:8]}",
                        action_type="create",
                        target_card_id=None,
                        proposed_card=card,
                        reason=f"Routine ingestion from customer correspondence ({msg.message_id})",
                    )
                    proposal.approve_as_routine_ai(
                        agent_name=self.agent_name,
                        statement=f"Routine AI secretary creation of {card_id} from {msg.message_id}",
                    )

                    tx_res = self.authority.execute_transaction(proposal, actor=self.agent_name)
                    thread_to_cards.setdefault(target_thread, []).append(card_id)
                    already_recorded_sources.add(msg.message_id)
                    created_cards.append({
                        "card_id": card_id,
                        "title": card.title,
                        "status": CardStatus.ACTIVE.value,
                        "tx_id": tx_res["tx_id"],
                        "source_message_id": msg.message_id,
                        "ambiguity_disclosed": False,
                    })

        return {
            "status": "COMPLETED",
            "lookback_days": lookback_days,
            "reference_time": ref_time.isoformat(),
            "total_messages_in_lookback": len(lookback_messages),
            "eligible_messages_ingested": len(eligible_messages) - len(already_ingested_skipped),
            "already_ingested_skipped_count": len(already_ingested_skipped),
            "already_ingested_skipped": already_ingested_skipped,
            "messages_excluded_by_privacy": privacy_skipped_audit["total_excluded_count"],
            "privacy_exclusions_audit": privacy_skipped_audit,
            "created_cards": created_cards,
            "superseded_cards": superseded_cards,
            "pending_corrections": pending_corrections,
            "storage_backend": self.storage_backend,
            "storage_disclosure": self.storage_disclosure,
        }

    def recall(self, query: str) -> Dict[str, Any]:
        """Search and recall active customer commitments, citing source provenance.
        
        Args:
            query: Keyword or customer/project name to search.
        """
        search_res = self.authority.search(query)
        
        matches = []
        for card_summary in search_res.get("active_matches", []):
            cid = card_summary["id"]
            read_res = self.authority.read_card_with_provenance(cid)
            card = read_res["card"]
            appr = read_res["approval_provenance"]
            srcs = read_res["source_verification"]

            matches.append({
                "card_id": card["id"],
                "title": card["title"],
                "summary": card["summary"],
                "decision": card.get("decision"),
                "reason": card.get("reason"),
                "revision": card.get("revision", 1),
                "supersedes": card.get("supersedes"),
                "updated_at": card.get("updated_at"),
                "sources": card.get("source_refs", []),
                "approval_classification": appr.get("classification"),
                "approval_disclaimer": appr.get("disclaimer"),
                "source_verification_status": srcs.get("verification_state", "unverified"),
                "is_source_verified": srcs.get("is_verified", False),
            })

        # Synthesize clear factual answer
        if not matches:
            direct_answer = (
                f"No active memory records found matching '{query}'. "
                "Note: A zero-result search means 'not found' in indexed records, "
                "not proof of nonexistence."
            )
        else:
            lines = [f"Found {len(matches)} active memory record(s) matching '{query}':"]
            for m in matches:
                src_txt = ", ".join([f"{s.get('ref_id', '')} ({s.get('origin', '')})" for s in m["sources"]])
                lines.append(f"\n- **{m['title']}** (ID: {m['card_id']}, Rev: {m['revision']}):")
                lines.append(f"  Summary: {m['summary']}")
                if m['decision']:
                    lines.append(f"  Decision / Commitment: {m['decision']}")
                lines.append(f"  Source: {src_txt} [Status: {m['source_verification_status']}]")
                if m['supersedes']:
                    lines.append(f"  Correction History: Supersedes earlier card '{m['supersedes']}'")
            direct_answer = "\n".join(lines)

        return {
            "query": query,
            "total_matches": len(matches),
            "matches": matches,
            "direct_answer": direct_answer,
            "disclaimer": search_res.get("disclaimer"),
            "storage_backend": self.storage_backend,
        }

    def get_card_history(self, card_id: str) -> Dict[str, Any]:
        """Read full traceable history of a memory card, including exact pre-correction archived revisions on Drive.
        
        Delegates to SingleMacDriveAuthority.read_card_history under shared lock.
        Surfaces immutable archived prior content, explicit unavailable/corrupted states,
        and full correction provenance links.
        """
        return self.authority.read_card_history(card_id)

    def identify_urgent_matters(
        self,
        mailbox: Optional[FictionalMailbox] = None,
        lookback_days: int = 14,
        reference_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Identify urgent customer matters requiring user attention.
        
        SAFETY GUARANTEE:
        This method solely identifies and surfaces urgent matters for the user's
        consideration. It NEVER sends email, creates drafts, or triggers any
        external side effects.
        """
        ref_time = reference_time or datetime.now(timezone.utc)
        if ref_time.tzinfo is None:
            ref_time = ref_time.replace(tzinfo=timezone.utc)

        urgent_items: List[Dict[str, Any]] = []

        # If mailbox is provided, inspect messages within lookback using the extractor
        if mailbox:
            msgs = mailbox.filter_by_lookback(lookback_days, reference_time=ref_time)
            eligible_msgs, _ = mailbox.apply_privacy_safeguards(msgs)
            
            for m in eligible_msgs:
                facts = self.extractor.extract_facts(
                    message_id=m.message_id,
                    thread_id=m.thread_id,
                    sender=m.sender,
                    subject=m.subject,
                    date=m.date,
                    body=m.body,
                    labels=m.labels,
                )
                if facts.is_urgent:
                    urgent_items.append({
                        "item_type": "email_message",
                        "id": m.message_id,
                        "thread_id": m.thread_id,
                        "subject": m.subject,
                        "sender": m.sender,
                        "date": m.date,
                        "urgency_reason": facts.urgency_reason or "Time-sensitive customer request or deadline",
                        "summary": facts.summary,
                        "action_needed": "Review customer notice and decide appropriate manual response.",
                        "external_action_status": "NO_ACTION_TAKEN",
                    })

        # Also inspect active memory cards in authority for urgent/rescheduled commitments
        active_snap = self.authority.get_active_snapshot()
        if active_snap:
            for cid, cinfo in active_snap.get("cards", {}).items():
                if cinfo.get("status") == CardStatus.ACTIVE.value:
                    tags = cinfo.get("tags", [])
                    title = cinfo.get("title", "")
                    if any("urgent" in t or "rescheduled" in t for t in tags) or "urgent" in title.lower():
                        full_read = self.authority.read_card_with_provenance(cid)
                        c = full_read["card"]
                        if not any(u.get("id") == c["id"] for u in urgent_items):
                            src_origin = c["source_refs"][0]["origin"] if c.get("source_refs") else "Unknown"
                            urgent_items.append({
                                "item_type": "active_memory_card",
                                "id": c["id"],
                                "subject": c["title"],
                                "sender": src_origin,
                                "date": c.get("updated_at"),
                                "urgency_reason": "Active memory card flagged as urgent or rescheduled deadline",
                                "summary": c["summary"],
                                "action_needed": "User review of active deadline/commitment required.",
                                "external_action_status": "NO_ACTION_TAKEN",
                            })

        report_lines = [
            f"Urgent Matters Report ({len(urgent_items)} item(s) requiring attention):",
            "SAFETY NOTICE: No emails have been sent and no external actions were taken. "
            "These items are surfaced solely for your review.",
        ]
        for idx, item in enumerate(urgent_items, 1):
            report_lines.append(
                f"\n[{idx}] {item['subject']} (Source: {item['id']})\n"
                f"    Urgency: {item['urgency_reason']}\n"
                f"    Summary: {item['summary']}\n"
                f"    Recommended Action: {item['action_needed']}\n"
                f"    External Action Status: {item['external_action_status']}"
            )

        return {
            "total_urgent_items": len(urgent_items),
            "urgent_items": urgent_items,
            "report_text": "\n".join(report_lines),
            "safety_guarantee": "ZERO_EMAIL_SENDING: No email sent, no drafts created, no external API side effects.",
        }

    def correct_memory(
        self,
        predecessor_card_id: str,
        updated_title: str,
        updated_summary: str,
        updated_decision: str,
        reason: str,
        source_ref: SourceRef,
        updated_tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Perform a conversational user correction of an active memory card.
        
        Creates a successor card linked via `supersedes`, marks the predecessor
        superseded, and executes the routine AI-managed transaction.
        """
        pred_read = self.authority.read_card_with_provenance(predecessor_card_id)
        pred_card = pred_read["card"]
        pred_rev = pred_card.get("revision", 1)
        pred_created_at = pred_card.get("created_at")

        succ_id = self._generate_card_id()
        tags = updated_tags or list(pred_card.get("tags", []))
        if "corrected" not in tags:
            tags.append("corrected")

        succ_card = MemoryCard(
            id=succ_id,
            title=updated_title,
            summary=updated_summary,
            tags=tags,
            status=CardStatus.ACTIVE,
            decision=updated_decision,
            reason=reason,
            source_refs=[source_ref],
            created_at=pred_created_at,
            updated_at=datetime.now(timezone.utc).isoformat(),
            verified_at=None,
            revision=pred_rev + 1,
            supersedes=predecessor_card_id,
            body_markdown=(
                f"### User-Initiated Correction\n"
                f"- **Predecessor:** {predecessor_card_id}\n"
                f"- **Reason:** {reason}\n\n"
                f"### Updated Commitment\n"
                f"{updated_summary}\n"
            ),
        )

        proposal = Proposal(
            proposal_id=f"prop-sec-corr-{uuid.uuid4().hex[:8]}",
            action_type="supersede",
            target_card_id=predecessor_card_id,
            proposed_card=succ_card,
            expected_revision=pred_rev,
            reason=reason,
        )
        proposal.approve_as_routine_ai(
            agent_name=self.agent_name,
            statement=f"Conversational user correction: supersede {predecessor_card_id} with {succ_id}",
        )

        tx_res = self.authority.execute_transaction(proposal, actor=self.agent_name)

        return {
            "status": "COMPLETED",
            "predecessor_card_id": predecessor_card_id,
            "successor_card_id": succ_id,
            "tx_id": tx_res["tx_id"],
            "reason": reason,
            "storage_backend": self.storage_backend,
        }

    def _reconcile_committed_decision_claim(
        self,
        record: PendingCorrectionRecord,
        active_snap: Optional[Dict[str, Any]] = None,
    ) -> ResolutionReceipt:
        """Reconcile and finalize an in-flight or interrupted decision claim for a resolved pending record.

        FAIL CLOSED:
        - If no durable decision claim exists for this pending record, fails closed with StorageInconsistentError.
        - Verifies exact claim-to-record binding (claim.pending_id == record.pending_id).
        - Verifies target card (predecessor) was superseded in storage snapshot.
        - Verifies successor card matches bound expected successor and contains [claim:{claim_id}] marker.
        - Verifies pending card on Drive is marked resolved with matching resolved_to and resolved_target.
        - Any mismatch, missing metadata, or unverified link raises StorageInconsistentError.
        - Reconstructs a complete ResolutionReceipt, marks record.status = PendingStatus.RESOLVED,
          sets record.resolution = receipt, and commits the decision claim.
        """
        if active_snap is None:
            active_snap = self.authority.get_active_snapshot()
        snap_cards = active_snap.get("cards", {}) if active_snap else {}

        # 1. Retrieve decision claim
        claim = self.authority.get_decision_claim(record.pending_id)
        if not claim:
            raise StorageInconsistentError(
                f"Integrity check failed: Drive pending card for '{record.pending_id}' is marked resolved, "
                f"but no matching decision claim exists in local registry. "
                "Cannot safely mark record resolved without verified claim provenance. Failing closed."
            )

        if claim.status not in (ClaimStatus.CLAIMED, ClaimStatus.COMMITTED):
            raise StorageInconsistentError(
                f"Integrity check failed: decision claim '{claim.claim_id}' for '{record.pending_id}' "
                f"is in invalid status '{claim.status}'. Failing closed."
            )

        # 2. Verify claim-to-record binding
        if claim.pending_id != record.pending_id:
            raise StorageInconsistentError(
                f"Mismatched pending card and decision claim: claim pending_id '{claim.pending_id}' "
                f"does not match record pending_id '{record.pending_id}'. Failing closed."
            )

        if record.active_claim_id and record.active_claim_id != claim.claim_id:
            raise StorageInconsistentError(
                f"Mismatched decision claim: record active_claim_id '{record.active_claim_id}' "
                f"does not match claim_id '{claim.claim_id}'. Failing closed."
            )

        # 3. Verify target predecessor in snapshot
        target_card_id = claim.target_card_id
        if not target_card_id or target_card_id not in snap_cards:
            raise StorageInconsistentError(
                f"Interrupted decision claim '{claim.claim_id}' detected for pending record '{record.pending_id}'. "
                f"Target card '{target_card_id}' bound to claim not found in storage snapshot. "
                "The transaction did not commit to storage before the interruption. "
                "Automatic unsafe retry is prohibited. Manual inspection and recovery required."
            )

        pred_entry = snap_cards[target_card_id]
        if pred_entry.get("status") != CardStatus.SUPERSEDED.value:
            raise StorageInconsistentError(
                f"Interrupted decision claim '{claim.claim_id}' detected for pending record '{record.pending_id}'. "
                f"Target card '{target_card_id}' bound to claim is not superseded on storage (status: '{pred_entry.get('status')}'). "
                "The transaction did not commit to storage before the interruption. "
                "Automatic unsafe retry is prohibited. Manual inspection and recovery required."
            )

        actual_succ = pred_entry.get("superseded_by")
        if not actual_succ:
            raise StorageInconsistentError(
                f"Integrity check failed: target card '{target_card_id}' superseded link missing on storage. Failing closed."
            )

        expected_succ = claim.expected_successor_card_id or claim.successor_card_id
        if expected_succ and actual_succ != expected_succ:
            raise StorageInconsistentError(
                f"Mismatched successor: target card '{target_card_id}' was superseded by an unrelated card '{actual_succ}' "
                f"(expected bound successor '{expected_succ}'). "
                f"In-flight claim '{claim.claim_id}' cannot be recovered. Failing closed."
            )

        # 4. Verify successor card in snapshot and read content
        if actual_succ not in snap_cards:
            raise StorageInconsistentError(
                f"Integrity check failed: successor card '{actual_succ}' missing from storage snapshot. Failing closed."
            )

        succ_entry = snap_cards[actual_succ]
        if succ_entry.get("supersedes") != target_card_id:
            raise StorageInconsistentError(
                f"Mismatched successor linkage: successor '{actual_succ}' supersedes '{succ_entry.get('supersedes')}', "
                f"expected '{target_card_id}'. Failing closed."
            )

        if claim.expected_revision is not None and succ_entry.get("revision") != claim.expected_revision + 1:
            raise StorageInconsistentError(
                f"Mismatched successor revision: successor '{actual_succ}' has revision {succ_entry.get('revision')}, "
                f"expected {claim.expected_revision + 1}. Failing closed."
            )

        try:
            succ_read = self.authority.read_card_with_provenance(actual_succ)
        except Exception as err:
            raise StorageInconsistentError(
                f"Failed to read successor card '{actual_succ}' during claim reconciliation: {err}"
            ) from err

        succ_card_obj = succ_read.get("card", {})
        claim_marker = f"[claim:{claim.claim_id}"
        body_text = succ_card_obj.get("body", "") or succ_card_obj.get("body_markdown", "")
        reason_text = succ_card_obj.get("reason", "") or ""
        if claim_marker not in body_text and claim_marker not in reason_text:
            raise StorageInconsistentError(
                f"Successor card '{actual_succ}' does not contain expected claim marker '{claim_marker}'. "
                "Unauthoritative successor or mismatched claim. Failing closed."
            )

        # 5. Verify pending card on storage
        p_card_id = record.pending_card_id
        if not p_card_id:
            # Conservative scan: find matching card with pending:{record.pending_id} in tags/reason
            matching_cids = []
            for c_id, c_data in snap_cards.items():
                if isinstance(c_data, dict) and c_data.get("status") in (
                    CardStatus.PENDING_RESOLUTION.value,
                    CardStatus.RESOLVED.value,
                ):
                    try:
                        c_read = self.authority.read_card_with_provenance(c_id)
                        c_card = c_read.get("card", {})
                        c_tags = c_card.get("tags", [])
                        c_reason = c_card.get("reason", "") or ""
                        if (
                            f"pending:{record.pending_id}" in c_tags
                            or f"[pending:{record.pending_id}]" in c_reason
                        ):
                            matching_cids.append(c_id)
                    except Exception:
                        pass
            if len(matching_cids) == 1:
                p_card_id = matching_cids[0]
                record.pending_card_id = p_card_id
            elif len(matching_cids) > 1:
                raise StorageInconsistentError(
                    f"Integrity check failed: multiple conflicting storage pending cards found for '{record.pending_id}': {matching_cids}."
                )

        if not p_card_id:
            raise StorageInconsistentError("Cannot verify pending card for recovered decision; manual review required.")
        if p_card_id:
            if p_card_id not in snap_cards:
                raise StorageInconsistentError(
                    f"Integrity check failed: pending card '{p_card_id}' missing from storage snapshot. Failing closed."
                )
            p_card_entry = snap_cards[p_card_id]
            if p_card_entry.get("status") != CardStatus.RESOLVED.value:
                raise StorageInconsistentError(
                    f"Integrity check failed: pending card '{p_card_id}' has unexpected status '{p_card_entry.get('status')}', "
                    f"expected '{CardStatus.RESOLVED.value}'. Failing closed."
                )

            resolved_to = p_card_entry.get("resolved_to")
            if resolved_to and resolved_to != actual_succ:
                raise StorageInconsistentError(
                    f"Mismatched pending card resolution: card '{p_card_id}' resolved_to '{resolved_to}' "
                    f"does not match bound successor '{actual_succ}'. Failing closed."
                )

            resolved_target = p_card_entry.get("resolved_target")
            if resolved_target and resolved_target != target_card_id:
                raise StorageInconsistentError(
                    f"Mismatched pending card target: card '{p_card_id}' resolved_target '{resolved_target}' "
                    f"does not match claim target '{target_card_id}'. Failing closed."
                )

            try:
                p_read = self.authority.read_card_with_provenance(p_card_id)
            except Exception as err:
                raise StorageInconsistentError(
                    f"Failed to read pending card '{p_card_id}' during claim reconciliation: {err}"
                ) from err

            p_card_obj = p_read.get("card", {})
            p_tags = p_card_obj.get("tags", [])
            p_reason = p_card_obj.get("reason", "") or ""

            has_p_match = (
                f"pending:{record.pending_id}" in p_tags
                or f"[pending:{record.pending_id}]" in p_reason
            )
            if not has_p_match:
                raise StorageInconsistentError(
                    f"Mismatched pending card: card '{p_card_id}' does not match record pending_id '{record.pending_id}'. Failing closed."
                )

            if (f"resolved_to:{actual_succ}" not in p_tags
                    or f"resolved_target:{target_card_id}" not in p_tags):
                raise StorageInconsistentError("Resolved pending card lacks verified target and successor links.")
            for tag in p_tags:
                if isinstance(tag, str) and tag.startswith("resolved_to:"):
                    tag_succ = tag.split("resolved_to:", 1)[1]
                    if tag_succ != actual_succ:
                        raise StorageInconsistentError(
                            f"Mismatched pending card tag: tag '{tag}' does not match bound successor '{actual_succ}'. Failing closed."
                        )
                elif isinstance(tag, str) and tag.startswith("resolved_target:"):
                    tag_target = tag.split("resolved_target:", 1)[1]
                    if tag_target != target_card_id:
                        raise StorageInconsistentError(
                            f"Mismatched pending card tag: tag '{tag}' does not match claim target '{target_card_id}'. Failing closed."
                        )

        # 6. Finalize decision claim and reconstruct ResolutionReceipt
        def observed_archive(card_id: str, revision: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
            history = active_snap.get("history_revisions", {})
            if not isinstance(history, dict) or type(revision) is not int:
                return None, None
            matches = [(name, info.get("sha256")) for name, info in history.items()
                       if isinstance(info, dict) and info.get("card_id") == card_id
                       and info.get("revision") == revision]
            return matches[0] if len(matches) == 1 else (None, None)

        predecessor_archive_fn, predecessor_archive_hash = observed_archive(target_card_id, claim.expected_revision)
        pending_revision = p_card_entry.get("revision")
        pending_archive_fn, pending_archive_hash = observed_archive(
            p_card_id, pending_revision - 1 if type(pending_revision) is int else None
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        claim.status = ClaimStatus.COMMITTED
        claim.successor_card_id = actual_succ
        claim.committed_at = claim.committed_at or now_iso
        self.authority.save_decision_claim(claim)

        tx_id = claim.tx_id or "unknown-unverified"
        receipt = ResolutionReceipt(
            pending_id=record.pending_id,
            target_card_id=target_card_id,
            expected_revision=claim.expected_revision,
            successor_card_id=actual_succ,
            tx_id=tx_id,
            resolved_at=claim.committed_at,
            caller_provenance=claim.caller_provenance or {},
            evidence=claim.evidence or "",
            history_archive_hash=predecessor_archive_hash,
            history_filename=predecessor_archive_fn,
            request_id=claim.request_id,
            claim_id=claim.claim_id,
            pending_card_id=p_card_id or record.pending_card_id,
            pending_archive_hash=pending_archive_hash,
            pending_archive_filename=pending_archive_fn,
        )
        record.status = PendingStatus.RESOLVED
        record.resolution = receipt
        record.active_claim_id = claim.claim_id
        if p_card_id and not record.pending_card_id:
            record.pending_card_id = p_card_id
        self.authority.save_pending_record(record)
        return receipt

    def reconcile_pending_records_from_storage(self) -> List[Dict[str, Any]]:
        """Reconcile pending correction records from authoritative storage cards.

        FAIL CLOSED: Any storage corruption or unreadable state raises StorageInconsistentError.
        Never fabricates missing metadata. Because active cards alone cannot prove whether an item
        was previously resolved (its successor could be superseded or deleted) or dismissed locally,
        any record reconstructed without a durable local original is marked RECOVERY_UNVERIFIED
        and strictly barred from resolution or dismissal until a separately verified recovery procedure.
        """
        if not hasattr(self.authority, "get_active_snapshot") or not hasattr(self.authority, "save_pending_record"):
            return []

        active_snap = self.authority.get_active_snapshot()
        if not active_snap or not isinstance(active_snap, dict):
            return []

        cards = active_snap.get("cards", {})
        if not isinstance(cards, dict):
            return []

        existing_pending_records = {}
        if hasattr(self.authority, "list_pending_records"):
            try:
                records = self.authority.list_pending_records()
                for rec in records:
                    if rec.status == PendingStatus.PREPARING:
                        cid = rec.pending_card_id
                        if cid and cid in cards:
                            try:
                                c_read = self.authority.read_card_with_provenance(cid)
                                c_payload = c_read.get("card", {})
                                c_tags = c_payload.get("tags", [])
                                c_reason = c_payload.get("reason", "") or ""
                                has_pending_match = (
                                    f"pending:{rec.pending_id}" in c_tags
                                    or f"[pending:{rec.pending_id}]" in c_reason
                                )
                                c_status = c_payload.get("status")
                                if (
                                    c_status == CardStatus.PENDING_RESOLUTION.value
                                    and has_pending_match
                                ):
                                    # Verified committed on Drive: promote PREPARING -> PENDING
                                    rec.status = PendingStatus.PENDING
                                    self.authority.save_pending_record(rec)
                                    existing_pending_records[rec.pending_id] = rec
                                    existing_pending_records[cid] = rec
                                    continue
                                elif (
                                    c_status == CardStatus.RESOLVED.value
                                    and has_pending_match
                                ):
                                    # Drive card resolved: MUST reconcile through verified claim-bound recovery
                                    self._reconcile_committed_decision_claim(rec, active_snap)
                                    existing_pending_records[rec.pending_id] = rec
                                    existing_pending_records[cid] = rec
                                    continue
                            except StorageInconsistentError:
                                raise
                            except Exception as err:
                                raise StorageInconsistentError(
                                    f"Integrity check failed: unable to verify PREPARING card '{cid}' against storage: {err}"
                                ) from err

                        # Absent from active snapshot: NEVER infer abort from absence.
                        # A concurrent transaction or indeterminate outcome across restart makes absence
                        # unsafe evidence of abort. Conservatively retain PREPARING status; resolution
                        # and dismissal remain strictly barred until the card is verified committed.
                        existing_pending_records[rec.pending_id] = rec
                        if cid:
                            existing_pending_records[cid] = rec
                        continue

                    elif rec.status == PendingStatus.PENDING:
                        cid = rec.pending_card_id
                        if not cid:
                            # Discover pending card id if missing
                            matching_cids = []
                            for c_id, c_data in cards.items():
                                if isinstance(c_data, dict) and c_data.get("status") in (
                                    CardStatus.PENDING_RESOLUTION.value,
                                    CardStatus.RESOLVED.value,
                                ):
                                    try:
                                        c_read = self.authority.read_card_with_provenance(c_id)
                                        c_card = c_read.get("card", {})
                                        c_tags = c_card.get("tags", [])
                                        c_reason = c_card.get("reason", "") or ""
                                        if (
                                            f"pending:{rec.pending_id}" in c_tags
                                            or f"[pending:{rec.pending_id}]" in c_reason
                                        ):
                                            matching_cids.append(c_id)
                                    except Exception as err:
                                        raise StorageInconsistentError(
                                            f"Integrity check failed: unable to read storage card '{c_id}' to resolve pending ID: {err}"
                                        ) from err
                            if len(matching_cids) == 1:
                                cid = matching_cids[0]
                                rec.pending_card_id = cid
                                self.authority.save_pending_record(rec)
                            elif len(matching_cids) > 1:
                                raise StorageInconsistentError(
                                    f"Integrity check failed: multiple conflicting storage pending cards found for '{rec.pending_id}': {matching_cids}."
                                )

                        if cid and cid in cards:
                            try:
                                c_read = self.authority.read_card_with_provenance(cid)
                                c_payload = c_read.get("card", {})
                                c_tags = c_payload.get("tags", [])
                                c_reason = c_payload.get("reason", "") or ""
                                has_pending_match = (
                                    f"pending:{rec.pending_id}" in c_tags
                                    or f"[pending:{rec.pending_id}]" in c_reason
                                )
                                if not has_pending_match:
                                    raise StorageInconsistentError(
                                        f"Mismatched pending card: card '{cid}' does not match PENDING record pending_id '{rec.pending_id}'."
                                    )
                                c_status = c_payload.get("status")
                                if c_status == CardStatus.RESOLVED.value:
                                    # Drive card resolved: MUST reconcile through verified claim-bound recovery
                                    self._reconcile_committed_decision_claim(rec, active_snap)
                                    existing_pending_records[rec.pending_id] = rec
                                    existing_pending_records[cid] = rec
                                    continue
                            except StorageInconsistentError:
                                raise
                            except Exception as err:
                                raise StorageInconsistentError(
                                    f"Integrity check failed: unable to verify PENDING card '{cid}' against storage: {err}"
                                ) from err

                    elif rec.status == PendingStatus.RESOLVED:
                        # If record is marked RESOLVED but missing resolution receipt, verify and recover receipt
                        if not rec.resolution:
                            self._reconcile_committed_decision_claim(rec, active_snap)

                    if rec.pending_card_id:
                        existing_pending_records[rec.pending_card_id] = rec
                    existing_pending_records[rec.pending_id] = rec
            except StorageInconsistentError:
                raise
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: corrupted pending records registry during reconciliation: {err}"
                ) from err

        recovered = []
        for card_id, card_data in cards.items():
            if not isinstance(card_data, dict):
                continue
            card_status = card_data.get("status")
            if card_status not in (CardStatus.PENDING_RESOLUTION.value, CardStatus.RESOLVED.value):
                continue

            # Read full card payload from storage (FAIL CLOSED on read failure)
            try:
                card_read = self.authority.read_card_with_provenance(card_id)
                card_payload = card_read.get("card", {})
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: unable to read storage pending card '{card_id}' during reconciliation. "
                    f"Failing closed. Cause: {err}"
                ) from err

            # Extract pending_id from tags or reason (FAIL CLOSED: do NOT invent fake ID)
            tags = card_payload.get("tags", [])
            pending_id = None
            candidate_card_ids = []
            is_negated_or_quoted = None

            for t in tags:
                if isinstance(t, str):
                    if t.startswith("pending:"):
                        pending_id = t.split("pending:", 1)[1]
                    elif t.startswith("candidate:"):
                        cand = t.split("candidate:", 1)[1]
                        if cand not in candidate_card_ids:
                            candidate_card_ids.append(cand)
                    elif t == "negated_quoted:true":
                        is_negated_or_quoted = True
                    elif t == "negated_quoted:false":
                        is_negated_or_quoted = False

            reason_str = card_payload.get("reason", "") or ""
            if not pending_id:
                m = re.search(r"\[pending:([^\]]+)\]", reason_str)
                if m:
                    pending_id = m.group(1)

            if not pending_id:
                raise StorageInconsistentError(
                    f"Corrupted pending card '{card_id}': missing mandatory pending_id in tags and reason. "
                    "Cannot safely reconcile without verified pending ID."
                )

            # Check if this pending card already has a durable local PendingCorrectionRecord
            if card_id in existing_pending_records or pending_id in existing_pending_records:
                continue

            # FAIL CLOSED: If negation context is unknown/missing from card metadata,
            # never mark as False; fail closed by setting True to prohibit unsafe resolution.
            if is_negated_or_quoted is None:
                is_negated_or_quoted = True

            # Reconstruct source refs strictly
            raw_srefs = card_payload.get("source_refs", [])
            source_refs = []
            for s in raw_srefs:
                if isinstance(s, dict):
                    source_refs.append(SourceRef.from_dict(s))
                elif isinstance(s, SourceRef):
                    source_refs.append(s)

            first_sref = source_refs[0] if source_refs else None
            msg_id = first_sref.ref_id if first_sref else ""
            thread_id = ""
            for t in tags:
                if isinstance(t, str) and t.startswith("thread:"):
                    thread_id = t.split("thread:", 1)[1]

            msg_date = first_sref.date if first_sref else card_payload.get("created_at", "")
            sender = first_sref.origin if first_sref else ""
            subject = card_payload.get("title", "")

            # Reconstructed without durable local original: MUST be marked RECOVERY_UNVERIFIED
            # Do NOT infer PENDING or RESOLVED from active cards alone.
            prec = PendingCorrectionRecord(
                pending_id=pending_id,
                message_id=msg_id,
                thread_id=thread_id,
                date=msg_date,
                sender=sender,
                subject=subject,
                extracted_summary=card_payload.get("summary", ""),
                proposed_decision=card_payload.get("decision"),
                proposed_reason=card_payload.get("reason"),
                source_refs=source_refs,
                candidate_card_ids=candidate_card_ids,
                ambiguity_reason=card_payload.get("reason", "Recovered from storage pending card"),
                is_negated_or_quoted=is_negated_or_quoted,
                created_at=card_payload.get("created_at", datetime.now(timezone.utc).isoformat()),
                status=PendingStatus.RECOVERY_UNVERIFIED,
                pending_card_id=card_id,
                raw_facts={
                    "title": card_payload.get("title", ""),
                    "tags": tags,
                    "is_recovery_unverified": True,
                    "recovery_warning": (
                        "Record was reconstructed from storage without a durable local original. "
                        "Resolution and dismissal are barred until a verified recovery procedure establishes true disposition."
                    ),
                },
            )

            self.authority.save_pending_record(prec)
            existing_pending_records[pending_id] = prec
            existing_pending_records[card_id] = prec
            recovered.append(prec.to_dict())

        return recovered

    def list_pending_corrections(
        self,
        thread_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List pending correction records requiring trusted caller review/resolution.
        
        Args:
            thread_id: Optional thread ID to filter pending records.
            status: Optional status string ("pending", "resolved", "dismissed").
        """
        p_status = PendingStatus(status) if status else None
        # Reconcile any pending cards in authoritative storage that lack local records
        if hasattr(self, "reconcile_pending_records_from_storage"):
            self.reconcile_pending_records_from_storage()

        if hasattr(self.authority, "list_pending_records"):
            records = self.authority.list_pending_records(thread_id=thread_id, status=p_status)
            return [r.to_dict() for r in records]
        return []

    def inspect_pending_correction(self, pending_id: str) -> Dict[str, Any]:
        """Inspect pending correction details with live candidate cards, statuses, and revisions.
        
        FAIL CLOSED: Any read error on candidate cards raises StorageInconsistentError.
        """
        if not hasattr(self.authority, "get_pending_record"):
            raise StorageInconsistentError("Authority does not support pending records registry.")

        record = self.authority.get_pending_record(pending_id)
        if not record and hasattr(self, "reconcile_pending_records_from_storage"):
            self.reconcile_pending_records_from_storage()
            record = self.authority.get_pending_record(pending_id)

        if not record:
            raise KeyError(f"Pending correction record '{pending_id}' not found.")

        # Inspect candidate cards with live state and current revisions
        live_candidates = []
        for cid in record.candidate_card_ids:
            try:
                card_read = self.authority.read_card_with_provenance(cid)
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: unable to read candidate card '{cid}' for pending inspection. "
                    f"Failing closed. Cause: {err}"
                ) from err
            cdict = card_read.get("card", {})
            live_candidates.append({
                "card_id": cdict.get("id"),
                "title": cdict.get("title"),
                "summary": cdict.get("summary"),
                "status": cdict.get("status"),
                "current_revision": cdict.get("revision", 1),
                "decision": cdict.get("decision"),
                "updated_at": cdict.get("updated_at"),
                "is_active": cdict.get("status") == CardStatus.ACTIVE.value,
            })

        return {
            "pending_id": record.pending_id,
            "status": record.status.value if isinstance(record.status, PendingStatus) else record.status,
            "message_context": {
                "message_id": record.message_id,
                "thread_id": record.thread_id,
                "date": record.date,
                "sender": record.sender,
                "subject": record.subject,
            },
            "proposed_facts": {
                "summary": record.extracted_summary,
                "decision": record.proposed_decision,
                "reason": record.proposed_reason,
            },
            "source_refs": [s.to_dict() for s in record.source_refs],
            "ambiguity_reason": record.ambiguity_reason,
            "is_negated_or_quoted": record.is_negated_or_quoted,
            "candidate_cards": live_candidates,
            "pending_card_id": record.pending_card_id,
            "created_at": record.created_at,
            "resolution": record.resolution.to_dict() if record.resolution else None,
            "dismissal_reason": record.dismissal_reason,
        }

    def resolve_pending_correction(
        self,
        pending_id: str,
        target_card_id: str,
        expected_revision: int,
        evidence: str,
        caller_provenance: Dict[str, Any],
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Accept an explicit trusted LOCAL caller decision to resolve an uncertain correction.
        
        TRUST BOUNDARY AND AUTHENTICATION QUALIFICATION:
        1. Local Trusted-Caller External Boundary:
           caller_provenance represents an external operational interface assumption.
           It does NOT constitute cryptographically authenticated human identity, non-repudiation,
           or permission verification for arbitrary code.
        2. Untrusted Payload Authority Prohibition:
           Untrusted email message headers, bodies, or extractor-generated facts must NEVER reach
           this entrypoint as authority. Resolutions MUST originate from an explicit caller decision.
        3. Local Storage Durability Boundary:
           Pending records, decision claims, and receipts are stored strictly in local state files
           (local_state_dir / "pending", local_state_dir / "claims"). They lack Google Drive durability.
           If local state is cleared, pending records cannot be recovered from Drive alone.
        
        STRICT FAIL-CLOSED & CONCURRENCY INVARIANTS:
        1. Whole-decision cross-process lock:
           Acquires self.authority.pending_lock (LOCK_EX) before reading or mutating decision state,
           preventing concurrent resolution/dismissal races.
        2. Protected decision claim before transaction:
           Durably persists PendingDecisionClaim bound to pending_id, target_card_id, expected_revision,
           evidence_hash, caller_provenance_hash, and request_id BEFORE initiating any Drive transaction.
        3. Restart / In-Flight Claim Recovery without Unsafe Retry:
           If an in-flight claim exists upon restart/recovery:
           - If the transaction committed to the active snapshot: safely finalizes receipt without
             re-executing any mutation.
           - If the transaction did NOT commit: fails closed with StorageInconsistentError, strictly
             forbidding unsafe automatic retries.
        4. Tamper & Conflict Detection:
           Detects and rejects conflicting targets, stale revisions, or identical request IDs with
           altered evidence or caller provenance.
        5. Predecessor Archive & Idempotency:
           Commits supersede transaction archiving predecessor with hash verification on Drive,
           advances claim to COMMITTED, and marks record RESOLVED.
        """
        # 1. Caller provenance & argument validation
        if not caller_provenance or not isinstance(caller_provenance, dict):
            raise ValueError(
                "caller_provenance must be a non-empty dictionary specifying local caller metadata. "
                "Note: caller_provenance is an external interface assumption, not authenticated human identity."
            )
        caller_id = caller_provenance.get("caller_id") or caller_provenance.get("actor") or "local_caller"

        if not evidence or not evidence.strip():
            raise ValueError("evidence must be a non-empty explanation/justification for resolving this correction.")

        evidence_str = evidence.strip()
        evidence_hash = hashlib.sha256(evidence_str.encode("utf-8")).hexdigest()
        prov_hash = hashlib.sha256(json.dumps(caller_provenance, sort_keys=True).encode("utf-8")).hexdigest()
        req_id = str(request_id).strip() if request_id else f"req-{uuid.uuid4().hex[:8]}"

        if not hasattr(self.authority, "pending_lock"):
            raise StorageInconsistentError("Authority missing cross-process pending decision lock.")

        # 2. Acquire whole-decision cross-process exclusive lock
        self.authority.pending_lock.acquire_exclusive(non_blocking=True)
        try:
            # 3. Retrieve pending record
            record = self.authority.get_pending_record(pending_id)
            if not record:
                raise KeyError(f"Pending correction record '{pending_id}' not found.")

            # Bar resolution on preparing, unverified reconstructed, or aborted records
            if record.status in (
                PendingStatus.PREPARING,
                PendingStatus.RECOVERY_UNVERIFIED,
                PendingStatus.ABORTED,
            ) or record.raw_facts.get("is_recovery_unverified"):
                raise StorageInconsistentError(
                    f"Cannot resolve pending record '{pending_id}': record is in '{record.status.value}' state "
                    "and has not been verified as active committed pending. Resolution is prohibited."
                )

            # 4. Check if record was previously dismissed
            if record.status == PendingStatus.DISMISSED:
                raise StorageInconsistentError(
                    f"Cannot resolve pending record '{pending_id}': record was previously dismissed "
                    f"({record.dismissal_reason})."
                )

            # 5. Check if record was already resolved
            if record.status == PendingStatus.RESOLVED:
                res = record.resolution
                if not res:
                    active_snap = self.authority.get_active_snapshot()
                    res = self._reconcile_committed_decision_claim(record, active_snap)

                # Validate conflicting target or revision
                if res.target_card_id != target_card_id or res.expected_revision != expected_revision:
                    raise StorageInconsistentError(
                        f"Conflicting resolution decision for pending record '{pending_id}': "
                        f"already resolved with target '{res.target_card_id}' (rev {res.expected_revision}), "
                        f"cannot re-resolve with target '{target_card_id}' (rev {expected_revision})."
                    )

                # Validate same request with changed evidence or provenance (tamper check)
                res_ev_hash = hashlib.sha256(res.evidence.strip().encode("utf-8")).hexdigest()
                res_prov_hash = hashlib.sha256(json.dumps(res.caller_provenance, sort_keys=True).encode("utf-8")).hexdigest()
                if (res.request_id and res.request_id == req_id) or (res.target_card_id == target_card_id):
                    if res_ev_hash != evidence_hash:
                        raise StorageInconsistentError(
                            f"Resolution decision rejected: evidence mismatch on repeated request '{req_id}'. "
                            "Existing resolution evidence cannot be altered."
                        )
                    if res_prov_hash != prov_hash:
                        raise StorageInconsistentError(
                            f"Resolution decision rejected: caller provenance mismatch on repeated request '{req_id}'. "
                            "Existing resolution caller context cannot be altered."
                        )

                # Return existing resolution receipt idempotently
                return {
                    "status": "ALREADY_RESOLVED_IDEMPOTENT",
                    "receipt": res.to_dict(),
                    "predecessor_card_id": target_card_id,
                    "successor_card_id": res.successor_card_id,
                    "tx_id": res.tx_id,
                    "message": f"Pending record '{pending_id}' was already resolved with identical target and revision.",
                }

            # 6. Check existing protected decision claim (Restart / Crash Recovery Check)
            claim = self.authority.get_decision_claim(pending_id)
            if claim and claim.status in (ClaimStatus.CLAIMED, ClaimStatus.COMMITTED):
                # An in-flight or interrupted decision claim exists!
                # Reject changed request_id
                if claim.request_id and claim.request_id != req_id:
                    raise StorageInconsistentError(
                        f"Decision claim rejected: request_id mismatch on in-flight claim for '{pending_id}'. "
                        f"Claim bound to request_id '{claim.request_id}', incoming call specified '{req_id}'."
                    )
                # Verify request parameters against existing claim
                if claim.target_card_id != target_card_id or claim.expected_revision != expected_revision:
                    raise StorageInconsistentError(
                        f"Conflicting in-flight decision claim active for pending record '{pending_id}': "
                        f"claim specifies target '{claim.target_card_id}' (rev {claim.expected_revision}), "
                        f"requested '{target_card_id}' (rev {expected_revision})."
                    )
                if claim.evidence_hash != evidence_hash:
                    raise StorageInconsistentError(
                        f"Decision claim rejected: evidence mismatch on in-flight claim for '{pending_id}'. "
                        "Original claim evidence cannot be altered."
                    )
                if claim.caller_provenance_hash != prov_hash:
                    raise StorageInconsistentError(
                        f"Decision claim rejected: caller provenance mismatch on in-flight claim for '{pending_id}'. "
                        "Original caller context cannot be altered."
                    )

                active_snap = self.authority.get_active_snapshot()
                receipt = self._reconcile_committed_decision_claim(record, active_snap)
                rec_ret = {
                    "status": "RECOVERED_COMMITTED_DECISION",
                    "receipt": receipt.to_dict(),
                    "predecessor_card_id": target_card_id,
                    "successor_card_id": receipt.successor_card_id,
                    "tx_id": receipt.tx_id,
                    "message": f"Recovered and finalized committed decision claim for '{pending_id}' without unsafe retry.",
                }
                if record.pending_card_id:
                    rec_ret["pending_card_id"] = record.pending_card_id
                return rec_ret

            # 7. Validation for new resolution
            if record.is_negated_or_quoted:
                raise ValueError(
                    f"Cannot resolve pending correction '{pending_id}': source message was in a negated, "
                    "quoted, or questioning context. Negated context cannot supersede active facts."
                )

            if target_card_id not in record.candidate_card_ids:
                raise ValueError(
                    f"Specified target '{target_card_id}' is not among candidate cards "
                    f"{record.candidate_card_ids} for pending correction '{pending_id}'."
                )

            # Live target read & status validation (FAIL CLOSED)
            try:
                target_read = self.authority.read_card_with_provenance(target_card_id)
            except Exception as err:
                raise StorageInconsistentError(
                    f"Integrity check failed: unable to read target card '{target_card_id}' for resolution. "
                    f"Failing closed before writes. Cause: {err}"
                ) from err

            target_dict = target_read.get("card", {})
            target_status = target_dict.get("status")
            if target_status != CardStatus.ACTIVE.value:
                raise StorageInconsistentError(
                    f"Target card '{target_card_id}' is not active (current status: '{target_status}'). "
                    "Cannot supersede an inactive, superseded, or pending card."
                )

            current_rev = target_dict.get("revision", 1)
            if current_rev != expected_revision:
                raise StorageInconsistentError(
                    f"Stale revision conflict on target '{target_card_id}': caller expected revision {expected_revision}, "
                    f"but current live revision is {current_rev}."
                )

            # Determine and verify pending_card_id on storage
            pending_card_id = record.pending_card_id
            active_snap = self.authority.get_active_snapshot()
            snap_cards = active_snap.get("cards", {}) if active_snap else {}

            if not pending_card_id:
                # Conservative scan: find matching card with pending:{pending_id} in tags/reason
                matching_p_cids = []
                for cid, cdata in snap_cards.items():
                    try:
                        c_read = self.authority.read_card_with_provenance(cid)
                        c_card = c_read.get("card", {})
                        c_tags = c_card.get("tags", [])
                        c_reason = c_card.get("reason", "") or ""
                        if f"pending:{record.pending_id}" in c_tags or f"[pending:{record.pending_id}]" in c_reason:
                            matching_p_cids.append((cid, c_card))
                    except Exception:
                        continue
                if len(matching_p_cids) == 1:
                    cid, c_card = matching_p_cids[0]
                    if c_card.get("status") == CardStatus.PENDING_RESOLUTION.value:
                        pending_card_id = cid
                        record.pending_card_id = cid
                        self.authority.save_pending_record(record)
                elif len(matching_p_cids) > 1:
                    raise StorageInconsistentError(
                        f"Integrity check failed: multiple conflicting pending cards found on storage for '{pending_id}': "
                        f"{[cid for cid, _ in matching_p_cids]}."
                    )

            if pending_card_id:
                if pending_card_id not in snap_cards:
                    raise StorageInconsistentError(
                        f"Integrity check failed: pending card '{pending_card_id}' for '{pending_id}' not found in storage snapshot."
                    )
                p_status = snap_cards[pending_card_id].get("status")
                if p_status != CardStatus.PENDING_RESOLUTION.value:
                    raise StorageInconsistentError(
                        f"Integrity check failed: pending card '{pending_card_id}' has unexpected status '{p_status}' on storage, "
                        f"expected '{CardStatus.PENDING_RESOLUTION.value}'."
                    )

            # 8. ATOMICALLY PERSIST PROTECTED DECISION CLAIM BEFORE ANY TRANSACTION
            claim_id = f"claim-{uuid.uuid4().hex[:8]}"
            succ_id = self._generate_card_id()
            claim = PendingDecisionClaim(
                claim_id=claim_id,
                request_id=req_id,
                pending_id=pending_id,
                target_card_id=target_card_id,
                expected_revision=expected_revision,
                expected_successor_card_id=succ_id,
                evidence=evidence_str,
                evidence_hash=evidence_hash,
                caller_provenance=caller_provenance,
                caller_provenance_hash=prov_hash,
                claimed_at=datetime.now(timezone.utc).isoformat(),
                status=ClaimStatus.CLAIMED,
            )
            claim.claim_digest = claim.compute_digest()
            self.authority.save_decision_claim(claim)
            record.active_claim_id = claim_id
            self.authority.save_pending_record(record)

            # 9. Construct successor card and supersede proposal
            raw_facts = record.raw_facts or {}
            title = raw_facts.get("title") or target_dict.get("title") or "Updated Agreement"
            tags = list(raw_facts.get("tags") or target_dict.get("tags") or [])
            if f"thread:{record.thread_id}" not in tags:
                tags.append(f"thread:{record.thread_id}")
            if f"resolved_pending:{record.pending_id}" not in tags:
                tags.append(f"resolved_pending:{record.pending_id}")
            if "secretary" not in tags:
                tags.append("secretary")
            tags = sorted(list(set(tags)))

            body_content = (
                f"### Customer Message Summary\n"
                f"- **From:** {record.sender}\n"
                f"- **Date:** {record.date}\n"
                f"- **Subject:** {record.subject}\n\n"
                f"### Extracted Facts\n"
                f"- **Summary:** {record.extracted_summary}\n"
                f"- **Decision / Terms:** {record.proposed_decision or 'Updated customer agreement'}\n"
                f"- **Reason / Rationale:** {record.proposed_reason or f'Resolved correction from message {record.message_id}'}\n\n"
                f"### Resolution Provenance\n"
                f"- **Resolved By:** {caller_id} (Local Caller Decision Boundary)\n"
                f"- **Evidence / Justification:** {evidence_str}\n"
                f"- **Pending Record ID:** {record.pending_id}\n"
                f"- **Decision Claim ID:** {claim_id}\n"
                f"- **Claim Digest:** {claim.claim_digest}\n"
                f"- **Bound Successor Card ID:** {succ_id}\n"
            )

            succ_card = MemoryCard(
                id=succ_id,
                title=title,
                summary=record.extracted_summary,
                tags=tags,
                status=CardStatus.ACTIVE,
                decision=record.proposed_decision or "Updated customer agreement",
                reason=f"Resolved pending correction {pending_id} by {caller_id} [claim:{claim_id}:{claim.claim_digest}]: {evidence_str}",
                source_refs=record.source_refs,
                created_at=target_dict.get("created_at", record.date),
                updated_at=record.date,
                verified_at=None,
                revision=expected_revision + 1,
                supersedes=target_card_id,
                body_markdown=body_content,
            )

            proposal = Proposal(
                proposal_id=f"prop-res-{uuid.uuid4().hex[:8]}",
                action_type="supersede",
                target_card_id=target_card_id,
                proposed_card=succ_card,
                expected_revision=expected_revision,
                pending_card_id=pending_card_id,
                reason=f"Resolved pending correction {pending_id} (claim {claim_id}): {evidence_str}",
            )
            proposal.approve_as_local_resolution(
                caller_provenance=caller_provenance,
                statement=f"Local caller resolution of pending {pending_id} onto {target_card_id} (rev {expected_revision}) [claim:{claim_id}:{claim.claim_digest}]: {evidence_str}",
            )

            # 10. Execute transaction under authority (FAILS CLOSED on partial failure)
            try:
                tx_res = self.authority.execute_transaction(proposal, actor=str(caller_id))
            except Exception as exc:
                if not getattr(self.authority, "_is_latched_indeterminate", False):
                    claim.status = ClaimStatus.ABORTED
                    claim.aborted_at = datetime.now(timezone.utc).isoformat()
                    claim.abort_reason = str(exc)
                    self.authority.save_decision_claim(claim)
                    record.active_claim_id = None
                    self.authority.save_pending_record(record)
                raise

            # 11. Finalize Claim & Pending Record with ResolutionReceipt
            now_iso = datetime.now(timezone.utc).isoformat()
            claim.status = ClaimStatus.COMMITTED
            claim.tx_id = tx_res["tx_id"]
            claim.successor_card_id = succ_id
            claim.committed_at = now_iso
            self.authority.save_decision_claim(claim)

            history_archive_hash = tx_res.get("history_archive_hash")
            history_filename = tx_res.get("history_filename")
            receipt = ResolutionReceipt(
                pending_id=record.pending_id,
                target_card_id=target_card_id,
                expected_revision=expected_revision,
                successor_card_id=succ_id,
                tx_id=tx_res["tx_id"],
                resolved_at=now_iso,
                caller_provenance=caller_provenance,
                evidence=evidence_str,
                history_archive_hash=history_archive_hash,
                history_filename=history_filename,
                request_id=req_id,
                claim_id=claim_id,
                pending_card_id=pending_card_id,
                pending_archive_hash=tx_res.get("pending_archive_hash"),
                pending_archive_filename=tx_res.get("pending_archive_filename"),
            )

            record.status = PendingStatus.RESOLVED
            record.resolution = receipt
            self.authority.save_pending_record(record)

            res_ret = {
                "status": "RESOLVED",
                "receipt": receipt.to_dict(),
                "predecessor_card_id": target_card_id,
                "successor_card_id": succ_id,
                "tx_id": tx_res["tx_id"],
            }
            if pending_card_id:
                res_ret["pending_card_id"] = pending_card_id
                res_ret["pending_archive_filename"] = tx_res.get("pending_archive_filename")
                res_ret["pending_archive_hash"] = tx_res.get("pending_archive_hash")
            return res_ret
        finally:
            self.authority.pending_lock.release()

    def dismiss_pending_correction(
        self,
        pending_id: str,
        reason: str,
        caller_provenance: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Dismiss a pending correction without superseding any card."""
        if not hasattr(self.authority, "get_pending_record"):
            raise StorageInconsistentError("Authority does not support pending records registry.")
        if not hasattr(self.authority, "pending_lock"):
            raise StorageInconsistentError("Authority missing cross-process pending decision lock.")

        self.authority.pending_lock.acquire_exclusive(non_blocking=True)
        try:
            record = self.authority.get_pending_record(pending_id)
            if not record:
                raise KeyError(f"Pending correction record '{pending_id}' not found.")
            if record.status in (
                PendingStatus.PREPARING,
                PendingStatus.RECOVERY_UNVERIFIED,
                PendingStatus.ABORTED,
            ) or record.raw_facts.get("is_recovery_unverified"):
                raise StorageInconsistentError(
                    f"Cannot dismiss pending record '{pending_id}': record is in '{record.status.value}' state "
                    "and has not been verified as active committed pending. Dismissal is prohibited."
                )
            if record.status == PendingStatus.RESOLVED:
                raise StorageInconsistentError(f"Cannot dismiss pending record '{pending_id}': already resolved.")
            if record.status == PendingStatus.DISMISSED:
                return {
                    "status": "ALREADY_DISMISSED_IDEMPOTENT",
                    "pending_id": pending_id,
                    "reason": record.dismissal_reason,
                }

            # Check if active decision claim exists
            claim = self.authority.get_decision_claim(pending_id)
            if claim and claim.status in (ClaimStatus.CLAIMED, ClaimStatus.COMMITTED):
                raise StorageInconsistentError(
                    f"Cannot dismiss pending record '{pending_id}': active decision claim in progress "
                    f"with status '{claim.status.value}'."
                )

            record.status = PendingStatus.DISMISSED
            record.dismissal_reason = reason
            record.dismissed_by = caller_provenance
            self.authority.save_pending_record(record)

            return {
                "status": "DISMISSED",
                "pending_id": pending_id,
                "reason": reason,
            }
        finally:
            self.authority.pending_lock.release()

    def recover_pending_decisions(self) -> List[Dict[str, Any]]:
        """Recover and reconcile in-flight decision claims across restarts without unsafe retry."""
        if hasattr(self, "reconcile_pending_records_from_storage"):
            self.reconcile_pending_records_from_storage()

        if not hasattr(self.authority, "list_decision_claims"):
            return []

        if not hasattr(self.authority, "pending_lock"):
            raise StorageInconsistentError("Authority missing cross-process pending decision lock.")

        results = []
        self.authority.pending_lock.acquire_exclusive(non_blocking=True)
        try:
            claims = self.authority.list_decision_claims()
            for claim in claims:
                if claim.status not in (ClaimStatus.CLAIMED, ClaimStatus.COMMITTED):
                    continue

                record = self.authority.get_pending_record(claim.pending_id)
                if not record or record.status == PendingStatus.RESOLVED:
                    continue

                # Check if storage transaction committed in active snapshot
                active_snap = self.authority.get_active_snapshot()
                snap_cards = active_snap.get("cards", {}) if active_snap else {}
                pred_entry = snap_cards.get(claim.target_card_id)

                committed_succ_id = None
                expected_succ = claim.expected_successor_card_id or claim.successor_card_id
                if pred_entry and pred_entry.get("status") == CardStatus.SUPERSEDED.value:
                    actual_succ = pred_entry.get("superseded_by")
                    if expected_succ and actual_succ != expected_succ:
                        results.append({
                            "pending_id": claim.pending_id,
                            "status": "UNRELATED_SUPERSEDING_TRANSACTION",
                            "claim_id": claim.claim_id,
                            "message": f"Predecessor superseded by unrelated card '{actual_succ}' instead of bound '{expected_succ}'.",
                        })
                        continue
                    if actual_succ and actual_succ in snap_cards:
                        succ_entry = snap_cards[actual_succ]
                        if (
                            succ_entry.get("supersedes") == claim.target_card_id
                            and succ_entry.get("revision") == claim.expected_revision + 1
                        ):
                            # Verify claim linkage in successor card content & reason
                            try:
                                succ_read = self.authority.read_card_with_provenance(actual_succ)
                                succ_card_obj = succ_read.get("card", {})
                                claim_marker = f"[claim:{claim.claim_id}"
                                body_text = succ_card_obj.get("body_markdown", "")
                                reason_text = succ_card_obj.get("reason", "")
                                if claim_marker in body_text or claim_marker in reason_text:
                                    committed_succ_id = actual_succ
                                else:
                                    results.append({
                                        "pending_id": claim.pending_id,
                                        "status": "UNAUTHORITATIVE_SUCCESSOR",
                                        "claim_id": claim.claim_id,
                                        "message": f"Successor card '{actual_succ}' missing claim marker '{claim_marker}'.",
                                    })
                                    continue
                            except Exception as err:
                                results.append({
                                    "pending_id": claim.pending_id,
                                    "status": "READ_VERIFICATION_FAILURE",
                                    "claim_id": claim.claim_id,
                                    "message": f"Failed to verify successor '{actual_succ}': {err}",
                                })
                                continue

                if committed_succ_id:
                    try:
                        receipt = self._reconcile_committed_decision_claim(record, active_snap)
                    except StorageInconsistentError as err:
                        results.append({
                            "pending_id": claim.pending_id,
                            "status": "RECOVERY_VERIFICATION_FAILED",
                            "claim_id": claim.claim_id,
                            "message": f"Resolution could not be verified; state preserved: {err}",
                        })
                        continue
                    results.append({
                        "pending_id": claim.pending_id,
                        "status": "RECOVERED_COMMITTED_DECISION",
                        "claim_id": claim.claim_id,
                        "successor_card_id": receipt.successor_card_id,
                    })
                else:
                    results.append({
                        "pending_id": claim.pending_id,
                        "status": "INTERRUPTED_UNCOMMITTED_CLAIM",
                        "claim_id": claim.claim_id,
                        "message": "Transaction did not commit. Automatic retry prohibited.",
                    })
            return results
        finally:
            self.authority.pending_lock.release()
