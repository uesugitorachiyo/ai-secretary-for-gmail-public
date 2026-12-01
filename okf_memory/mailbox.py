"""Fictional mailbox fixture and lookback filtering for AI secretary memory.

All data, email addresses, and customer references in this module are strictly fictional.
No real Gmail APIs are invoked, no real mailbox credentials or mail data are accessed,
and no email sending capabilities are provided.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional, Tuple
import re


@dataclass
class FictionalEmailMessage:
    """Represents a fictional email message in a user's mailbox."""
    message_id: str
    thread_id: str
    sender: str
    recipient: str
    subject: str
    date: str  # ISO 8601 UTC
    body: str
    labels: List[str] = field(default_factory=list)
    is_sensitive: bool = False
    is_urgent: bool = False
    urgency_reason: Optional[str] = None
    extracted_summary: Optional[str] = None
    extracted_decision: Optional[str] = None
    extracted_reason: Optional[str] = None
    extracted_tags: List[str] = field(default_factory=list)
    updates_thread_id: Optional[str] = None
    updates_card_id: Optional[str] = None

    def get_parsed_date(self) -> datetime:
        """Parse ISO date into datetime with UTC timezone."""
        d_str = self.date.replace("Z", "+00:00")
        return datetime.fromisoformat(d_str)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "message_id": self.message_id,
            "thread_id": self.thread_id,
            "sender": self.sender,
            "recipient": self.recipient,
            "subject": self.subject,
            "date": self.date,
            "body": self.body,
            "labels": list(self.labels),
            "is_sensitive": self.is_sensitive,
            "is_urgent": self.is_urgent,
            "urgency_reason": self.urgency_reason,
            "extracted_summary": self.extracted_summary,
            "extracted_decision": self.extracted_decision,
            "extracted_reason": self.extracted_reason,
            "extracted_tags": list(self.extracted_tags),
            "updates_thread_id": self.updates_thread_id,
            "updates_card_id": self.updates_card_id,
        }


class FictionalMailbox:
    """A collection of fictional email messages simulating a small-business mailbox."""

    def __init__(self, messages: Optional[List[FictionalEmailMessage]] = None):
        self.messages: List[FictionalEmailMessage] = messages or []

    def add_message(self, message: FictionalEmailMessage) -> None:
        self.messages.append(message)

    def filter_by_lookback(
        self,
        lookback_days: int,
        reference_time: Optional[datetime] = None,
    ) -> List[FictionalEmailMessage]:
        """Filter messages whose date is within lookback_days of reference_time.
        
        Args:
            lookback_days: Number of days to look back (e.g. 7, 14, 30, 90).
            reference_time: Reference timestamp; defaults to now (UTC).
        """
        if lookback_days <= 0:
            raise ValueError(f"lookback_days must be positive, got {lookback_days}")
        
        ref = reference_time or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        
        cutoff = ref - timedelta(days=lookback_days)
        
        matched: List[FictionalEmailMessage] = []
        for msg in self.messages:
            msg_dt = msg.get_parsed_date()
            if msg_dt >= cutoff and msg_dt <= ref:
                matched.append(msg)
        
        # Sort chronologically (oldest first so historical updates apply in sequence)
        matched.sort(key=lambda m: m.get_parsed_date())
        return matched

    def apply_privacy_safeguards(
        self,
        messages: List[FictionalEmailMessage],
    ) -> Tuple[List[FictionalEmailMessage], List[Dict[str, Any]]]:
        """Apply privacy safeguards to filter out excluded or sensitive messages.
        
        Safeguards:
        1. Messages labeled with 'AI Memory / Exclude' or 'exclude' (case-insensitive).
        2. Messages marked with is_sensitive=True.
        3. Messages containing sensitive patterns (credentials, auth tokens, passwords, payroll, SSN).
        
        Returns:
            (eligible_messages, skipped_audit_records)
        """
        eligible: List[FictionalEmailMessage] = []
        reason_counts: Dict[str, int] = {}
        total_excluded = 0

        sensitive_regex = re.compile(
            r"(?:password\s*[:=]|auth-token|secret-key|ssn\s*[:=]|salary\s*sheet|401k\s*contributions)",
            re.IGNORECASE,
        )

        for msg in messages:
            labels_lower = [l.lower() for l in msg.labels]
            is_excluded_label = any("exclude" in l for l in labels_lower)
            
            skip_reasons = []
            if is_excluded_label:
                skip_reasons.append("labeled_exclude")
            if msg.is_sensitive:
                skip_reasons.append("flagged_sensitive")
            if sensitive_regex.search(msg.body) or sensitive_regex.search(msg.subject):
                skip_reasons.append("sensitive_content_pattern_detected")

            if skip_reasons:
                total_excluded += 1
                for r in skip_reasons:
                    reason_counts[r] = reason_counts.get(r, 0) + 1
            else:
                eligible.append(msg)

        # Minimized audit: counts and reason categories only; never retain excluded subjects, IDs, or sensitive content
        skipped_audit_summary = {
            "total_excluded_count": total_excluded,
            "exclusion_reason_counts": reason_counts,
            "action": "EXCLUDED_BY_PRIVACY_SAFEGUARD",
        }
        return eligible, skipped_audit_summary


def get_standard_fictional_mailbox(reference_time: Optional[datetime] = None) -> FictionalMailbox:
    """Return a standard realistic fixture representing small-business correspondence.
    
    Anchored relative to reference_time (defaults to 2026-11-10T12:00:00Z).
    Includes:
    - Recent customer contract commitment (3 days ago)
    - Original shipment delivery milestone (5 days ago)
    - Urgent shipment rescheduled notice with action required (1 day ago - updates original milestone)
    - Urgent overdue hosting invoice notice (2 days ago)
    - Sensitive HR / payroll / credentials email with 'AI Memory / Exclude' label (6 days ago)
    - Vendor discount agreement (10 days ago)
    - Older marketing co-op agreement (45 days ago - outside 14d and 30d, inside 90d)
    - Archived historical lease record (120 days ago - outside 90d)
    """
    ref = reference_time or datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    d1 = (ref - timedelta(days=1, hours=2)).isoformat()
    d2 = (ref - timedelta(days=2, hours=4)).isoformat()
    d3 = (ref - timedelta(days=3, hours=1)).isoformat()
    d5 = (ref - timedelta(days=5, hours=3)).isoformat()
    d6 = (ref - timedelta(days=6, hours=5)).isoformat()
    d10 = (ref - timedelta(days=10, hours=2)).isoformat()
    d45 = (ref - timedelta(days=45, hours=6)).isoformat()
    d120 = (ref - timedelta(days=120, hours=1)).isoformat()

    messages = [
        FictionalEmailMessage(
            message_id="msg-2026-001",
            thread_id="thread-apex-01",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="secretary-user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date=d3,
            body=(
                "Hi team, following up on our call: Apex Retail approves the contract renewal "
                "for our 12-month retainer at $4,500/month starting Dec 1, 2026. "
                "Attached is the countersigned agreement. Let's schedule the kickoff next week."
            ),
            labels=["INBOX", "IMPORTANT"],
            is_sensitive=False,
            is_urgent=False,
            extracted_summary="Apex Retail confirmed 12-month contract renewal at $4,500/month starting Dec 1, 2026.",
            extracted_decision="12-month retainer renewal accepted at $4,500/month.",
            extracted_reason="Countersigned agreement received via email from Alice Vance.",
            extracted_tags=["customer:apex", "contract", "renewal", "retainer"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-002",
            thread_id="thread-bluesky-02",
            sender="Brian Miller <bmiller@bluesky-logistics.test>",
            recipient="secretary-user@mybiz.test",
            subject="Shipment Schedule Confirmation - Order #5582",
            date=d5,
            body=(
                "Order #5582 is booked on freight vessel Horizon. Estimated delivery to Chicago "
                "warehouse is set for Friday, November 14 at 16:00 UTC. Bill of lading #BL-9921 attached."
            ),
            labels=["INBOX", "LOGISTICS"],
            is_sensitive=False,
            is_urgent=False,
            extracted_summary="Blue Sky Logistics confirmed delivery of Order #5582 to Chicago warehouse on Friday Nov 14 at 16:00 UTC.",
            extracted_decision="Delivery milestone established for Friday Nov 14, 2026 at 16:00 UTC.",
            extracted_reason="Confirmed vessel booking on Horizon with bill of lading #BL-9921.",
            extracted_tags=["customer:bluesky", "logistics", "order-5582", "deadline"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-003",
            thread_id="thread-bluesky-02",
            sender="Brian Miller <bmiller@bluesky-logistics.test>",
            recipient="secretary-user@mybiz.test",
            subject="URGENT: Port Congestion - Order #5582 Delivery Rescheduled",
            date=d1,
            body=(
                "URGENT UPDATE regarding Order #5582: Due to acute port congestion, the delivery "
                "to Chicago warehouse has been rescheduled from Friday Nov 14 to Tuesday Nov 18 at 10:00 UTC. "
                "Action needed: please confirm acceptance of updated delivery window by Wednesday 17:00 UTC "
                "so dock staging can be locked in."
            ),
            labels=["INBOX", "URGENT"],
            is_sensitive=False,
            is_urgent=True,
            urgency_reason="Action needed by Wednesday 17:00 UTC to confirm rescheduled delivery window.",
            extracted_summary="Blue Sky Logistics rescheduled delivery of Order #5582 from Friday Nov 14 to Tuesday Nov 18 at 10:00 UTC due to port congestion.",
            extracted_decision="Rescheduled delivery milestone to Tuesday Nov 18, 2026 at 10:00 UTC.",
            extracted_reason="Port congestion delay on freight vessel Horizon; dock staging confirmation required by Wednesday 17:00 UTC.",
            extracted_tags=["customer:bluesky", "logistics", "order-5582", "deadline", "rescheduled"],
            updates_thread_id="thread-bluesky-02",
        ),
        FictionalEmailMessage(
            message_id="msg-2026-004",
            thread_id="thread-cedar-03",
            sender="Clara Davis <billing@cedar-grove.test>",
            recipient="secretary-user@mybiz.test",
            subject="Urgent: Overdue Server Hosting Invoice #9042 - Suspension Notice",
            date=d2,
            body=(
                "URGENT NOTICE: Cloud hosting invoice #9042 ($850.00) is 15 days overdue. "
                "Please submit remittance confirmation or payment receipt within 24 hours "
                "to avoid suspension of production server cluster."
            ),
            labels=["INBOX", "BILLING", "URGENT"],
            is_sensitive=False,
            is_urgent=True,
            urgency_reason="Production server cluster suspension notice unless remittance confirmed within 24 hours.",
            extracted_summary="Cedar Grove Tech issued urgent suspension notice for overdue hosting invoice #9042 ($850); requires confirmation within 24 hours.",
            extracted_decision="Pending payment confirmation required within 24 hours to prevent hosting suspension.",
            extracted_reason="15 days overdue notification for invoice #9042.",
            extracted_tags=["vendor:cedargrove", "hosting", "invoice-9042", "urgent-billing"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-005",
            thread_id="thread-hr-04",
            sender="HR Payroll <payroll-internal@mybiz.test>",
            recipient="secretary-user@mybiz.test",
            subject="CONFIDENTIAL: Executive Salary Adjustments & 401k Contributions",
            date=d6,
            body=(
                "CONFIDENTIAL: Internal salary sheet and temporary admin credentials: "
                "Auth-Token-Temp-9982. SSN records enclosed for annual tax filing. Do not share externally."
            ),
            labels=["AI Memory / Exclude", "CONFIDENTIAL", "HR"],
            is_sensitive=True,
            is_urgent=False,
            extracted_summary="Private payroll details.",
            extracted_tags=["internal", "hr", "payroll"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-006",
            thread_id="thread-delta-05",
            sender="David Park <dpark@delta-supplies.test>",
            recipient="secretary-user@mybiz.test",
            subject="Packaging Supply Order Discount Agreement",
            date=d10,
            body=(
                "Confirmed: Delta Supplies will apply a 15% bulk volume discount on all corrugated packaging "
                "orders over 5,000 units through Q1 2027. Discount code DELTA-Q1-15 activated."
            ),
            labels=["INBOX", "VENDORS"],
            is_sensitive=False,
            is_urgent=False,
            extracted_summary="Delta Supplies agreed to 15% volume discount on packaging orders over 5,000 units through Q1 2027.",
            extracted_decision="15% bulk packaging discount active for orders >5,000 units.",
            extracted_reason="Volume discount agreement for Q1 2027.",
            extracted_tags=["vendor:delta", "supplies", "discount", "pricing"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-007",
            thread_id="thread-echo-06",
            sender="Elena Rostova <elena@echo-partners.test>",
            recipient="secretary-user@mybiz.test",
            subject="Joint Marketing Co-op Terms - Fall 2026",
            date=d45,
            body=(
                "Echo Partners agrees to 50/50 cost sharing on the regional trade show booth "
                "up to $3,000 maximum contribution. Invoices to be reconciled within 30 days post-event."
            ),
            labels=["INBOX", "PARTNERSHIPS"],
            is_sensitive=False,
            is_urgent=False,
            extracted_summary="Echo Partners agreed to 50/50 cost sharing on regional trade show booth up to $3,000.",
            extracted_decision="50/50 cost sharing agreed up to $3,000 cap.",
            extracted_reason="Fall 2026 regional trade show partnership terms.",
            extracted_tags=["partner:echo", "marketing", "co-op"],
        ),
        FictionalEmailMessage(
            message_id="msg-2026-008",
            thread_id="thread-historic-07",
            sender="Historic Client <old@historic-archive.test>",
            recipient="secretary-user@mybiz.test",
            subject="Archived 2025 Office Lease Commencement",
            date=d120,
            body="Archived 2025 office lease record and building rules. Reference only.",
            labels=["ARCHIVE"],
            is_sensitive=False,
            is_urgent=False,
            extracted_summary="Historical 2025 office lease record.",
            extracted_tags=["archive", "lease"],
        ),
    ]

    return FictionalMailbox(messages)
