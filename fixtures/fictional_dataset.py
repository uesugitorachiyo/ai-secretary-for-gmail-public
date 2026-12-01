"""Fictional dataset generator for OKF shared memory tests and local validation.

All records, identities, dates, and references in this file are entirely fictional.
No real email addresses, personal data, or credentials are used.
"""

from typing import List
from okf_memory.models import MemoryCard, CardStatus, SourceRef, SourceVerificationState


def get_fictional_initial_cards() -> List[MemoryCard]:
    """Returns 10 diverse fictional memory cards for testing and local validation."""
    return [
        MemoryCard(
            id="okf-0001",
            title="Company A Q4 Project Milestone Deadline",
            summary="Company A final design delivery milestone is set for Friday at 17:00 UTC.",
            tags=["company-a", "milestone", "deadline", "project-aurora"],
            status=CardStatus.ACTIVE,
            decision="Milestone deadline accepted as Friday 17:00 UTC",
            reason="Confirmed in weekly supplier coordination message",
            source_refs=[
                SourceRef(
                    ref_id="fictional-msg-aurora-101",
                    source_type="email_header",
                    date="2026-11-01T09:15:00Z",
                    origin="Project Coordinator Taylor <taylor@fictional-corp-a.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                    details="Subject: [Aurora] Weekly Sprint & Delivery Deadlines",
                )
            ],
            created_at="2026-11-01T10:00:00Z",
            updated_at="2026-11-01T10:00:00Z",
            revision=1,
            body_markdown="Deliverables include 3D CAD models, package specification PDF, and verification checklist.",
        ),
        MemoryCard(
            id="okf-0002",
            title="Database Backup Retention Policy",
            summary="Production read replicas retain incremental binlogs for 14 days, weekly cold snapshots for 90 days.",
            tags=["infrastructure", "database", "retention", "compliance"],
            status=CardStatus.ACTIVE,
            decision="Retain binlogs for 14 days, cold snapshots for 90 days",
            reason="Balancing storage budget with disaster recovery audit standards",
            source_refs=[
                SourceRef(
                    ref_id="fictional-doc-infra-404",
                    source_type="document",
                    date="2026-10-15T14:30:00Z",
                    origin="Cloud Architect Jordan <jordan@fictional-tech.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-15T15:00:00Z",
            updated_at="2026-10-15T15:00:00Z",
            revision=1,
            body_markdown="Cold snapshots are saved to encrypted cloud storage with strict immutable write-once policy.",
        ),
        MemoryCard(
            id="okf-0003",
            title="Vendor Beta Licensing Agreement Terms",
            summary="Vendor Beta licenses renewed under tier-2 volume pricing with 30-day cancellation notice.",
            tags=["vendor", "contracts", "licensing", "finance"],
            status=CardStatus.ACTIVE,
            decision="Approved tier-2 volume renewal",
            reason="Cost reduction of 18% over standard per-seat licensing",
            source_refs=[
                SourceRef(
                    ref_id="fictional-msg-procure-202",
                    source_type="email_header",
                    date="2026-10-20T11:00:00Z",
                    origin="Procurement Lead Casey <casey@fictional-ops.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-20T11:45:00Z",
            updated_at="2026-10-20T11:45:00Z",
            revision=1,
            body_markdown="Annual review scheduled for September 2027.",
        ),
        MemoryCard(
            id="okf-0004",
            title="Frontend UI Design Token Standard",
            summary="Design system adopts rem-based typography scale with standard 8px grid spacing.",
            tags=["design-system", "frontend", "tokens", "css"],
            status=CardStatus.ACTIVE,
            decision="Adopt 8px base spacing grid and semantic color tokens",
            reason="Standardizing component styling across agent-generated UI widgets",
            source_refs=[
                SourceRef(
                    ref_id="fictional-pr-tokens-55",
                    source_type="manual_note",
                    date="2026-10-22T08:00:00Z",
                    origin="Lead Designer Morgan <morgan@fictional-studio.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-22T08:30:00Z",
            updated_at="2026-10-22T08:30:00Z",
            revision=1,
            body_markdown="Components must read semantic tokens from themes/tokens.json rather than hardcoding hex values.",
        ),
        MemoryCard(
            id="okf-0005",
            title="API Rate Limiting Thresholds",
            summary="External partner API endpoints are throttled at 120 requests/minute per authenticated client ID.",
            tags=["api", "security", "rate-limiting", "gateway"],
            status=CardStatus.ACTIVE,
            decision="Set partner tier limit to 120 req/min with token-bucket burst of 200",
            reason="Prevent DDoS and unexpected cloud billing surges",
            source_refs=[
                SourceRef(
                    ref_id="fictional-sec-memo-12",
                    source_type="document",
                    date="2026-10-25T16:00:00Z",
                    origin="Security Engineer Sam <sam@fictional-security.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-25T16:30:00Z",
            updated_at="2026-10-25T16:30:00Z",
            revision=1,
            body_markdown="Returns HTTP 429 Too Many Requests with Retry-After header in seconds.",
        ),
        MemoryCard(
            id="okf-0006",
            title="Customer Support Escalation Protocol",
            summary="Tier-1 support escalates unresolved billing tickets to accounting within 4 business hours.",
            tags=["support", "operations", "escalation", "sla"],
            status=CardStatus.ACTIVE,
            decision="4-hour SLA for billing dispute handoffs",
            reason="Customer churn prevention for disputed payment events",
            source_refs=[
                SourceRef(
                    ref_id="fictional-kb-sop-88",
                    source_type="manual_note",
                    date="2026-10-28T10:15:00Z",
                    origin="Support Manager Riley <riley@fictional-help.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-28T11:00:00Z",
            updated_at="2026-10-28T11:00:00Z",
            revision=1,
            body_markdown="All escalations must tag #billing-urgent in internal ticketing channel.",
        ),
        MemoryCard(
            id="okf-0007",
            title="Office Hardware Refresh Cycle",
            summary="Engineering workstations are refreshed every 36 months; battery health checks every 12 months.",
            tags=["it", "hardware", "office", "equipment"],
            status=CardStatus.ACTIVE,
            decision="3-year replacement cadence",
            reason="Depreciation schedule and warranty expiration alignment",
            source_refs=[
                SourceRef(
                    ref_id="fictional-it-ticket-901",
                    source_type="document",
                    date="2026-10-29T13:00:00Z",
                    origin="IT Operations Robin <robin@fictional-it.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-10-29T14:00:00Z",
            updated_at="2026-10-29T14:00:00Z",
            revision=1,
            body_markdown="Employees can purchase retired devices at fair market value after certified data wipe.",
        ),
        MemoryCard(
            id="okf-0008",
            title="Telemetry Data Privacy and PII Scrubbing",
            summary="All client telemetry pings must strip IP addresses and personal identifiers before persistence.",
            tags=["privacy", "telemetry", "gdpr", "security"],
            status=CardStatus.ACTIVE,
            decision="Mandatory one-way SHA-256 pseudonymization on client side",
            reason="Compliance with privacy principles and minimal retention guidelines",
            source_refs=[
                SourceRef(
                    ref_id="fictional-legal-memo-07",
                    source_type="document",
                    date="2026-11-02T09:00:00Z",
                    origin="Compliance Counsel Jamie <jamie@fictional-legal.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-11-02T10:00:00Z",
            updated_at="2026-11-02T10:00:00Z",
            revision=1,
            body_markdown="Automated integration test verifies no raw IP strings in telemetry message payloads.",
        ),
        MemoryCard(
            id="okf-0009",
            title="Open Source Dependency Vulnerability Triage SLA",
            summary="Critical CVE vulnerabilities (CVSS >= 9.0) must have patched releases or workarounds deployed within 48 hours.",
            tags=["security", "sla", "dependencies", "vulnerabilities"],
            status=CardStatus.ACTIVE,
            decision="48-hour SLA for CVSS 9.0+ critical security patches",
            reason="Standardized response playbook for third-party supply chain risks",
            source_refs=[
                SourceRef(
                    ref_id="fictional-sec-policy-03",
                    source_type="document",
                    date="2026-11-03T11:00:00Z",
                    origin="CISO Alex <alex@fictional-secops.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-11-03T11:30:00Z",
            updated_at="2026-11-03T11:30:00Z",
            revision=1,
            body_markdown="Automated daily scans run against all production lockfiles.",
        ),
        MemoryCard(
            id="okf-0010",
            title="Cloud Logging Retention and Export Cadence",
            summary="Application debug logs retained in cloud buffer for 7 days; access logs exported to cold storage weekly.",
            tags=["logging", "cloud", "audit", "observability"],
            status=CardStatus.ACTIVE,
            decision="7-day live buffer, 1-year archive for access logs",
            reason="Cost optimization and audit log compliance balance",
            source_refs=[
                SourceRef(
                    ref_id="fictional-ops-runbook-22",
                    source_type="document",
                    date="2026-11-04T15:00:00Z",
                    origin="Site Reliability Lead Jesse <jesse@fictional-sre.test>",
                    verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                )
            ],
            created_at="2026-11-04T15:30:00Z",
            updated_at="2026-11-04T15:30:00Z",
            revision=1,
            body_markdown="Log pipeline automatically truncates request bodies exceeding 64KB.",
        ),
    ]
