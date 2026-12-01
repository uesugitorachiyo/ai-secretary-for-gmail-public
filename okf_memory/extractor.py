"""Email extraction interface and deterministic rule-based extractor for AI Secretary.

ARCHITECTURAL DISCLOSURE:
General semantic extraction from arbitrary unconstrained natural-language email
requires an AI agent or LLM reasoning step. This module defines the formal
EmailExtractionInterface that an agent or model provides.

For local, deterministic, and offline testing without live model inference,
RuleBasedEmailExtractor is provided as a reference baseline implementing heuristic
pattern extraction from raw email subjects and bodies. We do NOT claim automatic
general extraction from unconstrained raw email without an agent.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any, Tuple
import re

DOMAIN_PATTERNS = {
    "contract_retainer": [
        r"\bretainer\b", r"\bmonthly fee\b", r"\bfee addendum\b", r"\bhourly rate\b",
        r"\bcontract renewal\b", r"\bbilling rate\b", r"\bconsulting agreement\b",
        r"\bpricing terms\b", r"\bpayment rate\b", r"\bcontract agreement\b"
    ],
    "server_hosting": [
        r"\bhosting\b", r"\bserver\b", r"\bram\b", r"\bcloud setup\b", r"\bcpu\b",
        r"\btier [0-9]+\b", r"\bhosting quote\b"
    ],
    "logistics_delivery": [
        r"\bshipment\b", r"\bfreight\b", r"\bbill of lading\b", r"\bwarehouse delivery\b",
        r"\bdelivery date\b", r"\bsample delivery\b", r"\bcarrier\b"
    ],
    "creative_design": [
        r"\bwireframes?\b", r"\bui\b", r"\bmockups?\b", r"\bredesign kickoff\b",
        r"\bcreative studio\b", r"\bdesign assets\b", r"\bbranding\b"
    ],
    "meeting_schedule": [
        r"\bteam lunch\b", r"\bcatering\b", r"\bcalendar invite\b", r"\bkickoff meeting\b",
        r"\bzoom link\b", r"\blunch delivery\b", r"\bmeeting time\b", r"\bdinner\b"
    ],
    "office_facilities": [
        r"\bparking pass\b", r"\bvisitor parking\b", r"\bbadge\b", r"\bbuilding access\b",
        r"\bparking spot\b", r"\bsecurity desk\b"
    ],
    "quarterly_planning": [
        r"\bquarterly planning\b", r"\bmilestone\b", r"\bphase [a-z]\b", r"\broadmap\b"
    ],
}


@dataclass
class ExtractedEmailFacts:
    """Structured business context extracted from an email message."""
    title: str
    summary: str
    decision: Optional[str] = None
    reason: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    is_urgent: bool = False
    urgency_reason: Optional[str] = None
    is_correction: bool = False
    updates_thread_id: Optional[str] = None
    uncertainties: List[str] = field(default_factory=list)
    target_subject: Optional[str] = None
    explicit_predecessor_id: Optional[str] = None
    is_negated_or_quoted: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "summary": self.summary,
            "decision": self.decision,
            "reason": self.reason,
            "tags": list(self.tags),
            "is_urgent": self.is_urgent,
            "urgency_reason": self.urgency_reason,
            "is_correction": self.is_correction,
            "updates_thread_id": self.updates_thread_id,
            "uncertainties": list(self.uncertainties),
            "target_subject": self.target_subject,
            "explicit_predecessor_id": self.explicit_predecessor_id,
            "is_negated_or_quoted": self.is_negated_or_quoted,
        }


class EmailExtractionInterface(ABC):
    """Abstract interface defining the contract for email context extraction."""

    @abstractmethod
    def extract_facts(
        self,
        message_id: str,
        thread_id: str,
        sender: str,
        subject: str,
        date: str,
        body: str,
        labels: Optional[List[str]] = None,
        context_active_cards: Optional[List[Dict[str, Any]]] = None,
        updates_card_id: Optional[str] = None,
    ) -> ExtractedEmailFacts:
        """Extract structured business facts from raw email message components."""
        pass


class RuleBasedEmailExtractor(EmailExtractionInterface):
    """Heuristic rule-based extractor for offline validation and synthetic messages.
    
    Parses unstructured email text using regex patterns, extracts commitments,
    detects urgency indicators, evaluates correction vs supplementary status,
    and records uncertainties.
    """

    def __init__(self):
        self._urgent_patterns = [
            (re.compile(r"\b(?:urgent|urgently)\b", re.IGNORECASE), "Flagged explicitly as urgent"),
            (re.compile(r"\b(?:overdue|past due)\b", re.IGNORECASE), "Payment or deadline is overdue"),
            (re.compile(r"\b(?:suspension notice|will be paused|service suspended)\b", re.IGNORECASE), "Service suspension notice"),
            (re.compile(r"\b(?:action needed|action required|immediate confirmation)\b", re.IGNORECASE), "Immediate customer action required"),
            (re.compile(r"\b(?:within 24 hours|within 48 hours|by tomorrow)\b", re.IGNORECASE), "Imminent deadline constraint"),
        ]

        self._correction_patterns = [
            re.compile(r"\b(?:rescheduled|reschedule|updated delivery|delivery changed|date changed)\b", re.IGNORECASE),
            re.compile(r"\b(?:correction|revised terms|addendum revised|supersedes?)\b", re.IGNORECASE),
            re.compile(r"\b(?:delay(?:ed)? to|postponed to|moved from .* to)\b", re.IGNORECASE),
        ]

        self._negation_patterns = [
            re.compile(r"\b(?:no|not|never|neither|without|didn't|did not|don't|do not|won't|will not|reject(?:ed)?|denied|cannot|can't)\s+(?:any\s+)?(?:correction|reschedule|rescheduled|rescheduling|revised|revision|addendum|change|update|fee increase)\b", re.IGNORECASE),
            re.compile(r"\bthere\s+is\s+no\s+(?:correction|change|update)\b", re.IGNORECASE),
            re.compile(r"\b(?:did\s+not|didn't|do\s+not|don't|will\s+not|won't|refuse\s+to|cannot|can't)\s+approve\b", re.IGNORECASE),
            re.compile(r"\bno\s+revised\s+terms\b", re.IGNORECASE),
            re.compile(r"\bnot\s+a\s+correction\b", re.IGNORECASE),
            re.compile(r"\bno\s+change\s+to\b", re.IGNORECASE),
            re.compile(r"\bterms\s+remain\s+(?:unchanged|the\s+same|active|as-is|in\s+effect)\b", re.IGNORECASE),
        ]

        self._question_patterns = [
            re.compile(r"\b(?:is there|are there|did you|did they|any)\s+(?:a\s+|any\s+)?(?:correction|reschedule|update|change)\s*\?", re.IGNORECASE),
            re.compile(r"\b(?:can we|could we|should we)\s+(?:reschedule|correct|update)\s*\?", re.IGNORECASE),
        ]

    def _separate_author_and_quoted_lines(self, body: str) -> Tuple[str, str]:
        """Separate unquoted author text from quoted, forwarded, or reply attribution blocks."""
        author_lines = []
        quoted_lines = []
        in_quote_block = False

        for line in body.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            # Quoted prefixes: > or |
            if stripped.startswith(">") or stripped.startswith("|"):
                quoted_lines.append(stripped.lstrip(">| ").strip())
                continue
            # Standard email reply / forward headers
            if re.match(r"^(?:on\s+.*(?:wrote|wrote:)|from\s*:|sent\s*:|to\s*:|subject\s*:|---\s*original\s+message\s*---)", stripped, re.IGNORECASE):
                in_quote_block = True
                quoted_lines.append(stripped)
                continue
            if in_quote_block:
                quoted_lines.append(stripped)
                continue
            author_lines.append(stripped)

        return "\n".join(author_lines), "\n".join(quoted_lines)

    def _detect_negation(self, text: str) -> bool:
        """Detect explicit negation of correction, reschedule, or agreement terms."""
        return any(p.search(text) for p in self._negation_patterns)

    def _detect_question_context(self, text: str) -> bool:
        """Detect whether correction keywords appear in a question context rather than affirmative statement."""
        return any(p.search(text) for p in self._question_patterns)

    def _extract_topic_domain(self, text: str) -> Optional[str]:
        """Classify message text into a substantive topic domain."""
        text_lower = text.lower()
        for domain, patterns in DOMAIN_PATTERNS.items():
            for pat in patterns:
                if re.search(pat, text_lower, re.IGNORECASE):
                    return domain
        return None

    def extract_facts(
        self,
        message_id: str,
        thread_id: str,
        sender: str,
        subject: str,
        date: str,
        body: str,
        labels: Optional[List[str]] = None,
        context_active_cards: Optional[List[Dict[str, Any]]] = None,
        updates_card_id: Optional[str] = None,
    ) -> ExtractedEmailFacts:
        clean_subj = subject.strip()
        clean_body = body.strip()

        author_body, quoted_body = self._separate_author_and_quoted_lines(clean_body)
        author_text = f"{clean_subj}\n{author_body}".strip()
        quoted_text = quoted_body.strip()
        combined_text = f"{clean_subj}\n{clean_body}".strip()

        # 1. Detect Urgency
        is_urgent = False
        urgency_reasons = []
        for pat, reason_desc in self._urgent_patterns:
            if pat.search(author_text):
                is_urgent = True
                urgency_reasons.append(reason_desc)
        urgency_reason = "; ".join(urgency_reasons) if urgency_reasons else None

        # 2. Detect Uncertainties / Speculative phrasing
        uncertainties = []
        if re.search(r"\b(?:tentative|provisional|unconfirmed|might change|subject to change)\b", combined_text, re.IGNORECASE):
            uncertainties.append("Commitment terms are tentative or subject to change.")
        if re.search(r"\b(?:pending approval|pending sign-off|awaiting internal review)\b", combined_text, re.IGNORECASE):
            uncertainties.append("Awaiting formal approval or counter-signature.")

        # 3. Detect Correction vs Negated vs Quoted vs Supplementary
        is_negated = self._detect_negation(author_text)
        is_question = self._detect_question_context(author_text)

        has_author_correction = any(pat.search(author_text) for pat in self._correction_patterns)
        has_quoted_correction = any(pat.search(quoted_text) for pat in self._correction_patterns)

        is_correction = False
        is_negated_or_quoted = False

        if has_author_correction or has_quoted_correction:
            is_correction = True
            if is_negated:
                is_negated_or_quoted = True
                uncertainties.append("Email explicitly negates correction/change; prior terms remain in effect.")
            elif is_question:
                is_negated_or_quoted = True
                uncertainties.append("Correction keyword detected in questioning context; not treated as an active correction.")
            elif not has_author_correction and has_quoted_correction:
                is_negated_or_quoted = True
                uncertainties.append("Correction pattern detected only in quoted reply text; not treated as an active correction.")

        # 4. Extract Topic Domain / Target Subject
        # Prioritize the author's actual body text over subject lines (which often carry inherited Re: headers)
        target_subject = self._extract_topic_domain(author_body) or self._extract_topic_domain(clean_subj)

        # 5. Explicit Predecessor ID from trusted caller ONLY (never scrape from untrusted message text)
        explicit_pred_id = updates_card_id

        # 6. Synthesize Summary from raw body lines (avoid greetings/signoffs/attachment boilerplate)
        clean_lines = []
        for line in author_body.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if re.match(r"^(?:hi\b|hello\b|dear\b|good morning\b|good afternoon\b)[^,\n]*[,!:]?$", stripped, re.IGNORECASE):
                continue
            if re.match(r"^(?:regards|best|best regards|thanks|sincerely|cheers)[^,\n]*[,!:]?$", stripped, re.IGNORECASE):
                continue
            clean_lines.append(stripped)

        normalized_body = " ".join(clean_lines) if clean_lines else author_text
        sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', normalized_body) if s.strip()]
        body_sentences = []
        for s in sentences:
            if re.search(r"\b(?:attached is|bill of lading .* attached|attachment attached)\b", s, re.IGNORECASE):
                continue
            if re.search(r"\b(?:let's schedule|let us know)\b", s, re.IGNORECASE):
                continue
            body_sentences.append(s)

        primary_text = body_sentences[0] if body_sentences else clean_subj
        if len(primary_text) > 180:
            summary = primary_text[:177].rsplit(" ", 1)[0] + "..."
        else:
            summary = primary_text

        # 7. Extract Decision / Agreement (guard against negated approvals)
        decision = None
        if re.search(r"\b(?:did not|didn't|do not|don't|will not|won't|cannot|can't|reject(?:ed)?|denied)\s+approv", author_text, re.IGNORECASE):
            decision = "Rejection or non-approval of proposed changes"
        elif not is_negated:
            m_dec = re.search(r"\b(?:approved|approves?|confirmed|agreed to|accepted|rescheduled delivery to|discount code [A-Z0-9-]+)\b[^\.\n;]+", author_text, re.IGNORECASE)
            if m_dec:
                decision = m_dec.group(0).strip()
            elif re.search(r"delivery is set for\s+([^\.\n;]+)", author_text, re.IGNORECASE):
                m_set = re.search(r"delivery is set for\s+([^\.\n;]+)", author_text, re.IGNORECASE)
                decision = f"Delivery scheduled for {m_set.group(1).strip()}"

        # 8. Extract Reason
        reason = None
        m_reason = re.search(r"\b(?:due to|because of|following up on|per our|in order to)\b[^\.\n;]+", author_text, re.IGNORECASE)
        if m_reason:
            reason = m_reason.group(0).strip()
        elif is_correction:
            reason = "Correction detected in customer correspondence."

        # 9. Extract Tags
        tags = ["secretary"]
        # Sender tag
        m_domain = re.search(r"@([a-zA-Z0-9-]+)(?:\.[a-zA-Z]+)+", sender)
        if m_domain:
            domain_name = m_domain.group(1).split("-")[0]
            tags.append(f"customer:{domain_name}")

        # Topic tags
        for kw, tag in [
            (r"\bcontract\b", "contract"),
            (r"\brenewal\b", "renewal"),
            (r"\bretainer\b", "retainer"),
            (r"\bshipment\b", "logistics"),
            (r"\bdelivery\b", "delivery"),
            (r"\bdeadline\b", "deadline"),
            (r"\binvoice\b", "invoice"),
            (r"\bhosting\b", "hosting"),
            (r"\bdiscount\b", "discount"),
            (r"\bpackaging\b", "packaging"),
            (r"\blunch\b|\bcatering\b", "meeting"),
            (r"\bparking\b", "facilities"),
            (r"\bmilestone\b|\bquarterly\b", "planning"),
        ]:
            if re.search(kw, combined_text, re.IGNORECASE):
                tags.append(tag)

        if is_urgent:
            tags.append("urgent")
        if is_correction:
            tags.append("rescheduled")

        return ExtractedEmailFacts(
            title=clean_subj,
            summary=summary,
            decision=decision,
            reason=reason,
            tags=sorted(list(set(tags))),
            is_urgent=is_urgent,
            urgency_reason=urgency_reason,
            is_correction=is_correction,
            updates_thread_id=thread_id if is_correction else None,
            uncertainties=uncertainties,
            target_subject=target_subject,
            explicit_predecessor_id=explicit_pred_id,
            is_negated_or_quoted=is_negated_or_quoted,
        )
