"""Narrowly scoped, explicit fictional-data live trial path for Google Drive validation.

BOUNDARIES & SAFETY INVARIANTS:
1. Isolated Showcase Account & Config Only:
   - Enforces GOOGLE_WORKSPACE_CLI_CONFIG_DIR matching ISOLATED_CONFIG_DIR.
   - Enforces GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file.
   - Refuses any global, default, or personal credentials.
   - Strictly scopes OAuth to https://www.googleapis.com/auth/drive.file.
   - Zero access to Gmail, Google Docs, Sheets, real messages, or unrelated files.
   - Zero emission of secrets, tokens, credentials, or personal email addresses.

2. Fresh Dedicated Subfolder Only:
   - Dedicated parent folder: PARENT_DEDICATED_FOLDER_ID (okf-phase2-test-0e1758feeaa9).
   - Real mutations are permitted ONLY within a freshly created subfolder (fictional-trial-[0-9a-f]{8}).
   - Pre-mutation check verifies subfolder is empty (0 files) and strictly a child of PARENT_DEDICATED_FOLDER_ID.
   - Direct mutations in the parent folder or any other folder fail closed.

3. Fixed Synthetic Fixtures Only:
   - Input proposals are strictly restricted to predefined immutable synthetic cards (Project Aurora milestone okf-0001, okf-0002).
   - Arbitrary text, user-supplied content, non-synthetic IDs, or modified fields are rejected upfront.
   - Approvals must be strict simulated_test_approval (is_simulated=True).
   - Self-declared human approval or unkeyed claims are strictly rejected.

4. Minimized Mutation Scope:
   - Bounded to maximum 2 transactions per trial (1 create + 1 supersede).
   - Payload size bounded (< 10 KB).
   - No bulk imports, no external attachments.

5. Fail-Closed on Uncertainty:
   - Network errors, timeouts, or API discrepancies halt execution immediately.
   - Empty listing following create timeout remains UNKNOWN; automatic retry is forbidden.
   - External edit detection enforces clean state.
   - Automated recovery from interrupted promotion remains disabled; storage fails closed.

6. Non-Production Showcase Disclaimer:
   - Immutability on Drive is a writer convention, not a cloud storage guarantee.
   - Drive API / GWS CLI does not provide atomic CAS, linearizable coordinator, or multi-client fencing.
   - This experiment validates local authority coordination over Drive storage conventions in an isolated test folder only.
"""

import os
import threading
import re
import sys
import json
import uuid
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Tuple, Union

from .models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    Proposal,
    ApprovalRecord,
    UnapprovedWriteError,
    DrivePreconditionNotSupportedError,
    StorageInconsistentError,
    ExternalEditDetectedError,
)
from .drive_adapter import (
    BaseDriveAdapter,
    BoundedGWSDriveAdapter,
    MockDriveAdapter,
    DriveFileInfo,
    DriveConnectionStatus,
    ALLOWED_OAUTH_SCOPES,
)
from .authority import SingleMacDriveAuthority, _atomic_durable_write


PARENT_DEDICATED_FOLDER_ID = "fictional-folder-not-configured"
ISOLATED_CONFIG_DIR_DESKTOP = "./.local-only-not-configured"
ISOLATED_CONFIG_DIR_VERIFICATION = "./.local-only-not-configured"
ISOLATED_CONFIG_DIR = ISOLATED_CONFIG_DIR_VERIFICATION
ALLOWED_ISOLATED_CONFIG_DIRS = {
    str(Path(ISOLATED_CONFIG_DIR_DESKTOP).resolve()),
    str(Path(ISOLATED_CONFIG_DIR_VERIFICATION).resolve()),
}
REQUIRED_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DEFAULT_SHOWCASE_ACCOUNT = "okf-showcase@example.test"
MOCK_SHOWCASE_AUTHORIZED_ACCOUNT = "mock-showcase-authorized@example.test"
MAX_TRIAL_TRANSACTIONS = 2
TRIAL_SUBFOLDER_RE = re.compile(r"^fictional-trial-[0-9a-f]{8}$")


def resolve_showcase_authorized_account(
    explicit_account: Optional[str] = None,
    config_dir: Optional[str] = None,
    use_mock: bool = False,
) -> str:
    """Resolve and enforce the explicitly authorized showcase account for the local trial.

    Order of precedence:
    1. Explicit caller argument (must be non-empty string)
    2. OKF_SHOWCASE_AUTHORIZED_ACCOUNT or OKF_TRIAL_AUTHORIZED_ACCOUNT environment variable
    3. Isolated config .authorized_account file (if present in authorized isolated dir)
    4. For mock mode only: dedicated mock fixture account MOCK_SHOWCASE_AUTHORIZED_ACCOUNT

    Fails closed if no authorized account can be resolved for live execution.
    Never prints or stores personal identifiers in public artifacts.
    """
    if use_mock:
        return (explicit_account or MOCK_SHOWCASE_AUTHORIZED_ACCOUNT).strip()

    if explicit_account and explicit_account.strip():
        return explicit_account.strip()

    env_acc = os.environ.get("OKF_SHOWCASE_AUTHORIZED_ACCOUNT") or os.environ.get("OKF_TRIAL_AUTHORIZED_ACCOUNT")
    if env_acc and env_acc.strip():
        return env_acc.strip()

    cfg = Path(config_dir or ISOLATED_CONFIG_DIR_VERIFICATION).resolve()
    if str(cfg) in ALLOWED_ISOLATED_CONFIG_DIRS:
        acc_file = cfg / ".authorized_account"
        if acc_file.is_file():
            f_acc = acc_file.read_text(encoding="utf-8").strip()
            if f_acc:
                return f_acc

    raise DrivePreconditionNotSupportedError(
        "Real Drive execution refused: no authorized showcase account configured. "
        "An explicitly authorized account must be provided (via authorized_account argument, "
        "--authorized-account CLI flag, OKF_SHOWCASE_AUTHORIZED_ACCOUNT environment variable, "
        "or isolated config .authorized_account file). Refusing execution with arbitrary or unconfigured account."
    )


# =====================================================================
# FIXED SYNTHETIC FIXTURES
# =====================================================================

def get_synthetic_fixture_card_1() -> MemoryCard:
    """Return immutable synthetic baseline card 1 (Project Aurora milestone deadline)."""
    return MemoryCard(
        id="okf-0001",
        title="Project Aurora Milestone Deadline",
        summary="Final design deliverables milestone is scheduled for Friday 2026-11-13 at 17:00 UTC.",
        tags=["project-aurora", "milestone", "deadline"],
        status=CardStatus.ACTIVE,
        decision="Establish authoritative baseline milestone for Project Aurora.",
        reason="Project kickoff coordination requirements.",
        revision=1,
        supersedes=None,
        superseded_by=None,
        source_refs=[
            SourceRef(
                ref_id="src-email-header-01",
                source_type="fictional_email_header",
                date="2026-11-10",
                origin="engineering-lead",
                verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                details="Header Date: 2026-11-10; Subject: Project Aurora Baseline",
            )
        ],
        created_at="2026-11-10T12:00:00Z",
        updated_at="2026-11-10T12:00:00Z",
        body_markdown="Deliverables include 3D CAD models, package specification PDF, and verification checklist.",
    )


def get_synthetic_fixture_card_2() -> MemoryCard:
    """Return immutable synthetic successor card 2 (Project Aurora rescheduled)."""
    return MemoryCard(
        id="okf-0002",
        title="Project Aurora Milestone Deadline (Rescheduled)",
        summary="Final design deliverables milestone is rescheduled to Monday 2026-11-16 at 17:00 UTC.",
        tags=["project-aurora", "milestone", "deadline"],
        status=CardStatus.ACTIVE,
        decision="Reschedule delivery deadline to Monday 2026-11-16 per executive review.",
        reason="Executive committee request for extended QA review period.",
        revision=1,
        supersedes="okf-0001",
        superseded_by=None,
        source_refs=[
            SourceRef(
                ref_id="src-coordination-call-02",
                source_type="fictional_calendar_invite",
                date="2026-11-10",
                origin="program-manager",
                verification_state=SourceVerificationState.FICTIONAL_UNVERIFIED,
                details="Invite Date: 2026-11-10; Title: Aurora Schedule Alignment",
            )
        ],
        created_at="2026-11-10T16:00:00Z",
        updated_at="2026-11-10T16:00:00Z",
        body_markdown="Executive review approved extension to Monday 17:00 UTC.",
    )


ALLOWED_SYNTHETIC_CARDS = {
    "okf-0001": get_synthetic_fixture_card_1(),
    "okf-0002": get_synthetic_fixture_card_2(),
}


EXPECTED_REASONS = {
    "okf-0001": "Initial milestone record creation for Project Aurora baseline.",
    "okf-0002": "Reschedule Project Aurora milestone per executive committee alignment.",
}

ALLOWED_ACTORS = {"antigravity_trial"}


def validate_synthetic_trial_proposal(proposal: Proposal, actor: str = "antigravity_trial") -> None:
    """Verify that a proposal and actor conform strictly to the fixed synthetic fixture.
    
    Constrains ALL data actually serialized and transmitted:
    - Actor is whitelisted ('antigravity_trial')
    - Exact concrete types: type(proposal) is Proposal, type(card) is MemoryCard, type(approval_record) is ApprovalRecord
    - Proposal ID matches 'prop-[0-9a-f]{8}'
    - All 15 MemoryCard fields match synthetic fixture field-for-field
    - Rendered card markdown matches fixture byte-for-byte (defeating spoofed to_dict)
    - Proposal reason, action_type, and target match fixture
    - Proposal warnings and duplicate_warnings are empty
    - Approvals must be strict simulated_test_approval (is_simulated=True, approver='simulated_reviewer')
    - Statement, timestamps, and digests inspected and bound to proposal content
    - Rejects any unwhitelisted card ID, modified field, arbitrary text, or unkeyed human claims
    """
    if actor not in ALLOWED_ACTORS:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: actor '{actor}' is not authorized. Trial strictly requires actor in {ALLOWED_ACTORS}."
        )

    # 1. Exact concrete type checks
    if type(proposal) is not Proposal:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: exact concrete Proposal type required (got {type(proposal).__name__})."
        )
    card = proposal.proposed_card
    if type(card) is not MemoryCard:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: card must be exact concrete MemoryCard type (got {type(card).__name__})."
        )

    # 2. Strict proposal_id format check (bounded alphanumeric/hyphen/underscore, max 32 chars)
    if not isinstance(proposal.proposal_id, str) or not re.fullmatch(r"prop-[0-9a-zA-Z_-]{1,32}", proposal.proposal_id):
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: proposal_id '{proposal.proposal_id}' must match 'prop-[0-9a-zA-Z_-]{{1,32}}'."
        )

    # 3. Created at timestamp check
    if not isinstance(proposal.created_at, str):
        raise DrivePreconditionNotSupportedError("Proposal created_at must be string timestamp.")
    try:
        datetime.fromisoformat(proposal.created_at)
    except Exception:
        raise DrivePreconditionNotSupportedError("Proposal created_at is not a valid ISO timestamp.")

    if card.id not in ALLOWED_SYNTHETIC_CARDS:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: card id '{card.id}' is not in authorized synthetic fixture."
        )

    expected = ALLOWED_SYNTHETIC_CARDS[card.id]
    expected_reason = EXPECTED_REASONS[card.id]

    # Validate action_type and card structure
    if card.id == "okf-0001":
        if proposal.action_type != "create":
            raise DrivePreconditionNotSupportedError("Proposal for okf-0001 must have action_type='create'.")
        if proposal.target_card_id is not None:
            raise DrivePreconditionNotSupportedError("Proposal for okf-0001 must not specify target_card_id.")
        if card.supersedes is not None:
            raise DrivePreconditionNotSupportedError("okf-0001 cannot specify supersedes.")
    elif card.id == "okf-0002":
        if proposal.action_type != "supersede":
            raise DrivePreconditionNotSupportedError("Proposal for okf-0002 must have action_type='supersede'.")
        if proposal.target_card_id != "okf-0001":
            raise DrivePreconditionNotSupportedError("Proposal for okf-0002 must target okf-0001.")
        if card.supersedes != "okf-0001":
            raise DrivePreconditionNotSupportedError("okf-0002 must supersede okf-0001.")
        if proposal.expected_revision != 1:
            raise DrivePreconditionNotSupportedError("okf-0002 expected_revision must be 1.")

    # Validate proposal metadata fields
    if proposal.reason != expected_reason:
        raise DrivePreconditionNotSupportedError("Proposal reason diverges from authorized synthetic fixture.")
    if proposal.warnings or proposal.duplicate_warnings:
        raise DrivePreconditionNotSupportedError("Proposal warnings must be empty in synthetic trial.")

    # Full card field equality check across ALL 15 fields
    card_dict = card.to_dict()
    expected_dict = expected.to_dict()
    if card_dict != expected_dict:
        mismatched_keys = [k for k in expected_dict if card_dict.get(k) != expected_dict.get(k)]
        raise DrivePreconditionNotSupportedError(
            f"Proposal card fields diverge from authorized synthetic fixture ({len(mismatched_keys)} fields differ). "
            "Arbitrary text, modified attributes, and unwhitelisted content are rejected."
        )

    # Strictly validate serialized content bytes to defeat subclasses spoofing to_dict()
    rendered_card = card.render_markdown()
    expected_rendered = expected.render_markdown()
    if rendered_card != expected_rendered:
        raise DrivePreconditionNotSupportedError(
            "Proposal card rendered markdown content diverges from authorized synthetic fixture."
        )

    # Approval classification checks
    if not proposal.is_approved or not proposal.is_verified_approval():
        raise UnapprovedWriteError("Proposal lacks verified approval.")

    classification = proposal.get_approval_classification()
    if classification != "simulated_test_approval":
        raise UnapprovedWriteError(
            f"Proposal has approval classification '{classification}'. Live trial permits only "
            "'simulated_test_approval'. Human authorization or unkeyed claims are strictly rejected."
        )

    if type(proposal.approval_record) is not ApprovalRecord:
        raise UnapprovedWriteError(
            f"Proposal approval_record must be exact concrete ApprovalRecord type (got {type(proposal.approval_record).__name__})."
        )

    rec = proposal.approval_record
    if type(rec.is_simulated) is not bool or not rec.is_simulated:
        raise UnapprovedWriteError("Proposal approval record must have strict boolean is_simulated=True.")
    if rec.approver != "simulated_reviewer" or proposal.approved_by != "simulated_reviewer":
        raise UnapprovedWriteError("Proposal approval record approver must be strictly 'simulated_reviewer'.")

    # Validate approval timestamp
    if not isinstance(rec.approved_at, str):
        raise UnapprovedWriteError("Approval approved_at must be string timestamp.")
    try:
        datetime.fromisoformat(rec.approved_at)
    except Exception:
        raise UnapprovedWriteError("Approval approved_at is not a valid ISO timestamp.")
    if proposal.approved_at != rec.approved_at:
        raise UnapprovedWriteError("Proposal approved_at does not match approval record approved_at.")

    # Validate statement format and length
    if not isinstance(rec.statement, str) or len(rec.statement) > 200:
        raise UnapprovedWriteError("Approval statement invalid or too long (max 200 chars).")
    if "\n" in rec.statement or "\r" in rec.statement:
        raise UnapprovedWriteError("Approval statement must not contain newlines or control characters.")
    expected_stmt_prefix = f"Simulated reviewer approval of proposal {proposal.proposal_id} at "
    if not rec.statement.startswith(expected_stmt_prefix):
        raise UnapprovedWriteError("Approval statement format does not match required bounded pattern.")

    # Validate approval digest
    if not isinstance(rec.approved_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", rec.approved_digest):
        raise UnapprovedWriteError("Approval approved_digest must match 'sha256:[0-9a-f]{64}'.")
    computed_digest = proposal.compute_digest()
    if rec.approved_digest != computed_digest:
        raise UnapprovedWriteError("Approval approved_digest does not match proposal content digest.")
    if proposal.approved_digest != rec.approved_digest:
        raise UnapprovedWriteError("Proposal approved_digest does not match approval record digest.")


# =====================================================================
# LIVE TRIAL CONTEXT
# =====================================================================

@dataclass
class FictionalLiveTrialContext:
    """Security and scoping boundary context for a bounded live Drive trial."""
    trial_subfolder_name: str
    trial_subfolder_id: str
    parent_folder_id: str = PARENT_DEDICATED_FOLDER_ID
    config_dir: str = ISOLATED_CONFIG_DIR
    is_authorized: bool = False
    authorized_account: Optional[str] = None
    max_transactions: int = MAX_TRIAL_TRANSACTIONS
    disclaimer: str = (
        "EXPERIMENTAL FICTIONAL SHOWCASE ONLY. Not for production use. Cloud storage immutability, "
        "atomic CAS, and distributed consensus are not provided by Drive API/GWS CLI."
    )

    def validate(self) -> None:
        """Validate trial context configuration against strict invariants."""
        if not self.is_authorized:
            raise DrivePreconditionNotSupportedError(
                "Trial context rejected: is_authorized=False. Explicit authorization required."
            )
        if not TRIAL_SUBFOLDER_RE.match(self.trial_subfolder_name):
            raise DrivePreconditionNotSupportedError(
                f"Invalid trial subfolder name '{self.trial_subfolder_name}'. Must match 'fictional-trial-[0-9a-f]{{8}}'."
            )
        if self.parent_folder_id != PARENT_DEDICATED_FOLDER_ID:
            raise DrivePreconditionNotSupportedError(
                f"Parent folder ID '{self.parent_folder_id}' does not match authorized dedicated parent '{PARENT_DEDICATED_FOLDER_ID}'."
            )
        actual_cfg = str(Path(self.config_dir).resolve())
        if actual_cfg not in ALLOWED_ISOLATED_CONFIG_DIRS:
            raise DrivePreconditionNotSupportedError(
                f"Isolated config dir '{self.config_dir}' does not match authorized showcase paths ({ALLOWED_ISOLATED_CONFIG_DIRS})."
            )
        if self.trial_subfolder_id == self.parent_folder_id:
            raise DrivePreconditionNotSupportedError(
                "Trial subfolder ID cannot equal parent folder ID; mutations must be isolated in a subfolder."
            )
        if self.max_transactions > MAX_TRIAL_TRANSACTIONS:
            raise DrivePreconditionNotSupportedError(
                f"max_transactions ({self.max_transactions}) exceeds allowed limit ({MAX_TRIAL_TRANSACTIONS})."
            )


# =====================================================================
# BOUNDED LIVE TRIAL AUTHORITY
# =====================================================================

class BoundedLiveTrialAuthority(SingleMacDriveAuthority):
    """Narrowly scoped authority strictly for explicit fictional-data live Drive trials.
    
    Permits real Drive validation ONLY under the following strict preconditions:
    1. Adapter concrete type MUST be BoundedGWSDriveAdapter or MockDriveAdapter (for offline tests).
    2. An explicit authorized FictionalLiveTrialContext must be attached.
    3. Adapter's config_dir must match ISOLATED_CONFIG_DIR.
    4. Adapter's keyring_backend must be 'file'.
    5. Adapter's dedicated_folder_id must match the verified trial subfolder.
    6. Inputs are restricted field-for-field to the fixed synthetic fixture.
    7. A per-authority-instance in-memory successful-transaction quota applies (max 2).
    8. Approvals must be simulated_test_approval with is_simulated=True.
    9. Fails closed immediately on any network timeout, listing discrepancy, or external edit.
    10. Zero automatic recovery or retries.
    """

    def __init__(
        self,
        local_state_dir: Union[str, Path],
        adapter: BaseDriveAdapter,
        trial_context: FictionalLiveTrialContext,
        drive_folder_name: str = "OKF-Memory",
    ):
        self.trial_context = trial_context
        self.adapter = adapter
        self._trial_tx_count = 0
        self._trial_mutex = threading.RLock()
        self._validate_trial_preconditions()
        super().__init__(local_state_dir=local_state_dir, adapter=adapter, drive_folder_name=drive_folder_name)

    def _validate_trial_preconditions(self) -> None:
        """Validate adapter and context boundaries before any action."""
        if not self.trial_context or not self.trial_context.is_authorized:
            raise DrivePreconditionNotSupportedError(
                "BoundedLiveTrialAuthority initialization rejected: trial_context is missing or not authorized."
            )
        self.trial_context.validate()

        # Strict concrete adapter type check: only BoundedGWSDriveAdapter or MockDriveAdapter (offline testing)
        adapter_type = type(self.adapter)
        if adapter_type not in (BoundedGWSDriveAdapter, MockDriveAdapter):
            raise DrivePreconditionNotSupportedError(
                f"BoundedLiveTrialAuthority strictly rejects adapter type '{adapter_type.__name__}'. "
                "Only concrete BoundedGWSDriveAdapter (or MockDriveAdapter for offline tests) is permitted."
            )

        if adapter_type is BoundedGWSDriveAdapter:
            actual_cfg = str(Path(self.adapter.config_dir).resolve())
            if actual_cfg not in ALLOWED_ISOLATED_CONFIG_DIRS:
                raise DrivePreconditionNotSupportedError(
                    f"BoundedLiveTrialAuthority rejected: adapter config_dir '{actual_cfg}' "
                    f"is not in authorized isolated configs: {ALLOWED_ISOLATED_CONFIG_DIRS}."
                )
            if self.adapter.keyring_backend != "file":
                raise DrivePreconditionNotSupportedError(
                    f"BoundedLiveTrialAuthority rejected: adapter keyring_backend '{self.adapter.keyring_backend}' must be 'file'."
                )
            if self.adapter.dedicated_folder_id != self.trial_context.trial_subfolder_id:
                raise DrivePreconditionNotSupportedError(
                    f"BoundedLiveTrialAuthority rejected: adapter dedicated_folder_id '{self.adapter.dedicated_folder_id}' "
                    f"does not match trial subfolder '{self.trial_context.trial_subfolder_id}'."
                )

            # Independently prove folder parentage via Drive API metadata
            cmd = [
                self.adapter.bin_path,
                "drive",
                "files",
                "get",
                "--params",
                json.dumps({"fileId": self.trial_context.trial_subfolder_id, "fields": "id,name,mimeType,parents,trashed"}),
            ]
            try:
                info = self.adapter._execute_gws_command(cmd)
            except Exception as e:
                raise DrivePreconditionNotSupportedError(
                    f"Folder parentage verification failed: unable to query subfolder metadata ({e})."
                )
            if info.get("mimeType") != "application/vnd.google-apps.folder":
                raise DrivePreconditionNotSupportedError("Trial target on Drive is not a folder.")
            if info.get("name") != self.trial_context.trial_subfolder_name:
                raise DrivePreconditionNotSupportedError("Trial subfolder name mismatch on Drive.")
            if info.get("trashed"):
                raise DrivePreconditionNotSupportedError("Trial subfolder on Drive is trashed.")
            parents = info.get("parents", [])
            if self.trial_context.parent_folder_id not in parents:
                raise DrivePreconditionNotSupportedError(
                    f"Folder parentage verification failed: trial subfolder parent {parents} "
                    f"does not match authorized dedicated parent '{self.trial_context.parent_folder_id}'."
                )

            # Verify authenticated showcase account identity using reliable evidence
            if not self.trial_context.authorized_account:
                raise DrivePreconditionNotSupportedError(
                    "Real Drive execution refused: authenticated showcase account identity cannot be reliably verified "
                    "(trial authorized_account is not configured)."
                )
            conn = self.adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: authenticated showcase account identity cannot be reliably verified "
                    f"({conn.diagnostic_message})."
                )
            if not self.adapter.intended_account or self.adapter.intended_account.strip().lower() != self.trial_context.authorized_account.strip().lower():
                raise DrivePreconditionNotSupportedError(
                    "Real Drive execution refused: adapter intended_account does not match trial authorized account."
                )

            if REQUIRED_DRIVE_SCOPE not in conn.granted_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: required scope '{REQUIRED_DRIVE_SCOPE}' missing."
                )
            unauthorized_scopes = [s for s in conn.granted_scopes if s not in ALLOWED_OAUTH_SCOPES]
            if unauthorized_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: unauthorized scope(s) present: {sorted(unauthorized_scopes)}. "
                    "Only exact allowlist (drive.file and openid/email/profile/userinfo) is permitted."
                )

            # Independently prove fresh creation on first transaction
            if self._trial_tx_count == 0:
                files = self.adapter.list_files(parent_id=self.trial_context.trial_subfolder_id)
                if len(files) > 0:
                    raise StorageInconsistentError(
                        f"Trial subfolder '{self.trial_context.trial_subfolder_name}' is not clean: "
                        f"contains {len(files)} existing files prior to trial start."
                    )

        elif adapter_type is MockDriveAdapter:
            # Mock adapter account verification
            conn = self.adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError("Mock Drive adapter is disconnected or account unverified.")
            if self.trial_context.authorized_account and self.adapter.account_identity != self.trial_context.authorized_account:
                raise DrivePreconditionNotSupportedError(
                    "Mock Drive execution refused: account identity does not match authorized showcase account."
                )

            # Mock adapter folder parentage verification
            fid = self.trial_context.trial_subfolder_id
            if fid not in self.adapter.folders:
                raise DrivePreconditionNotSupportedError(f"Mock Drive folder '{fid}' not found.")
            folder_info = self.adapter.folders[fid]
            if folder_info.get("parent_id") != self.trial_context.parent_folder_id:
                raise DrivePreconditionNotSupportedError(
                    f"Folder parentage verification failed in mock: parent '{folder_info.get('parent_id')}' "
                    f"does not match authorized parent '{self.trial_context.parent_folder_id}'."
                )
            if folder_info.get("name") != self.trial_context.trial_subfolder_name:
                raise DrivePreconditionNotSupportedError("Trial subfolder name mismatch in mock.")

            # Independently prove fresh creation on first transaction
            if self._trial_tx_count == 0:
                files = self.adapter.list_files(parent_id=fid)
                if len(files) > 0:
                    raise StorageInconsistentError(
                        f"Trial subfolder '{self.trial_context.trial_subfolder_name}' is not clean: "
                        f"contains {len(files)} existing files prior to trial start."
                    )

    def _execute_transaction_under_lock(
        self,
        proposal: Proposal,
        actor: str = "antigravity_trial",
    ) -> Dict[str, Any]:
        """Execute transaction under exclusive OS flock with trial guards applied directly.
        
        Applies adapter, parentage, per-instance quota, and fictional fixture checks to this entry point.
        The quota is not coordinated across separate authority instances or processes.
        """
        # Serialize quota checking and updates for this authority instance.
        with self._trial_mutex:
            result = self._execute_serialized_trial(proposal, actor)
            result["trial_tx_count"] = self._trial_tx_count
            return result

    def _execute_serialized_trial(self, proposal: Proposal, actor: str) -> Dict[str, Any]:
        # 0. Enforce indeterminate state latch: fail closed on prior uncertain create or crash
        if self._is_latched_indeterminate or self.latch_file.is_file():
            raise StorageInconsistentError(
                "Authority is latched in an INDETERMINATE state due to a prior unconfirmed or "
                "interrupted transaction. Automatic retries and cleanup are strictly forbidden. "
                "Manual inspection and recovery required before any further operations."
            )

        # 1. Validate preconditions (parentage, fresh creation, account verification, isolated config)
        self._validate_trial_preconditions()

        # 2. Enforce the per-authority-instance in-memory successful-transaction quota.
        if self._trial_tx_count >= self.trial_context.max_transactions:
            raise DrivePreconditionNotSupportedError(
                f"BoundedLiveTrialAuthority transaction quota exceeded: "
                f"maximum {self.trial_context.max_transactions} transactions permitted."
            )

        # 3. Constrain all proposal, card, and actor data serialized/transmitted
        validate_synthetic_trial_proposal(proposal, actor=actor)

        # 4. Delegate to super implementation under OS flock
        result = super()._execute_transaction_under_lock(proposal, actor)
        self._trial_tx_count += 1
        return result

    def execute_transaction(
        self,
        proposal: Proposal,
        actor: str = "antigravity_trial",
    ) -> Dict[str, Any]:
        """Execute a live trial transaction under strict synthetic fixture and quota restrictions."""
        result = self._execute_transaction_under_lock(proposal, actor)
        result["trial_subfolder_id"] = self.trial_context.trial_subfolder_id
        return result


# =====================================================================
# FICTIONAL LIVE TRIAL RUNNER
# =====================================================================

def _create_exclusive_latch(path: Path, payload: Dict[str, Any]) -> None:
    """Claim a trial once; leave any uncertain latch in place for manual review."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise StorageInconsistentError("Subfolder creation latch already exists; refusing retry.") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    if os.name == "posix":
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


class FictionalLiveTrialRunner:
    """Orchestrates an end-to-end bounded live Drive trial under strict safety bounds."""

    def __init__(
        self,
        base_adapter: Optional[BaseDriveAdapter] = None,
        use_mock: bool = False,
        local_state_root: Optional[Path] = None,
        authorized_account: Optional[str] = None,
        config_dir: Optional[str] = None,
    ):
        self.use_mock = use_mock
        self.local_state_root = local_state_root or Path(__file__).resolve().parent.parent
        self.base_adapter = base_adapter
        self.config_dir = config_dir or ISOLATED_CONFIG_DIR_VERIFICATION

        # Require independently configured authorized account; NEVER derive authorization from base_adapter intended_account
        if self.use_mock:
            mock_acc = authorized_account
            if not mock_acc and self.base_adapter and hasattr(self.base_adapter, "account_identity") and self.base_adapter.account_identity:
                mock_acc = self.base_adapter.account_identity
            self.authorized_account = (mock_acc or MOCK_SHOWCASE_AUTHORIZED_ACCOUNT).strip()
        else:
            # Live execution requires independent configuration (explicit argument, env var, or config file)
            # Never inspect or derive authorization from caller-supplied adapter intended_account or account_identity!
            try:
                self.authorized_account = resolve_showcase_authorized_account(
                    explicit_account=authorized_account,
                    config_dir=self.config_dir,
                    use_mock=False,
                )
            except DrivePreconditionNotSupportedError:
                self.authorized_account = None

        # Reject mismatched adapter/mode before any I/O
        if self.base_adapter is not None:
            if self.use_mock and type(self.base_adapter) is not MockDriveAdapter:
                raise DrivePreconditionNotSupportedError(
                    f"Adapter mode mismatch: use_mock=True but supplied base_adapter is "
                    f"'{type(self.base_adapter).__name__}' (expected MockDriveAdapter). Refused before any I/O."
                )
            if not self.use_mock and type(self.base_adapter) is not BoundedGWSDriveAdapter:
                raise DrivePreconditionNotSupportedError(
                    f"Adapter mode mismatch: use_mock=False but supplied base_adapter is "
                    f"'{type(self.base_adapter).__name__}' (expected BoundedGWSDriveAdapter). Refused before any I/O."
                )

    def _init_base_adapter(self) -> BaseDriveAdapter:
        if self.base_adapter:
            return self.base_adapter
        if self.use_mock:
            mock = MockDriveAdapter(
                account_identity=self.authorized_account,
                dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            )
            # Register parent folder in mock folders store
            mock.folders[PARENT_DEDICATED_FOLDER_ID] = {
                "name": "okf-phase2-test-0e1758feeaa9",
                "etag": "etag-parent",
                "modified_time": datetime.now(timezone.utc).isoformat(),
                "parent_id": None,
            }
            return mock
        return BoundedGWSDriveAdapter(
            dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=self.config_dir,
            keyring_backend="file",
            intended_account=self.authorized_account,
        )

    def validate_base_adapter_authorization(self, base_adapter: BaseDriveAdapter) -> None:
        """Verify all real-account, identity, config, and parent authorization BEFORE any mutation on Drive.
        
        Strictly prevents creating subfolders or executing writes on unverified or mismatched accounts.
        Does NOT rely on caller-supplied intended_account as proof.
        """
        adapter_type = type(base_adapter)
        if adapter_type not in (BoundedGWSDriveAdapter, MockDriveAdapter):
            raise DrivePreconditionNotSupportedError(
                f"Base adapter rejected: type '{adapter_type.__name__}' is not authorized. "
                "Only BoundedGWSDriveAdapter (or MockDriveAdapter for offline tests) is permitted."
            )

        if base_adapter.dedicated_folder_id != PARENT_DEDICATED_FOLDER_ID:
            raise DrivePreconditionNotSupportedError(
                f"Base adapter dedicated_folder_id '{base_adapter.dedicated_folder_id}' is not parent '{PARENT_DEDICATED_FOLDER_ID}'."
            )

        if adapter_type is BoundedGWSDriveAdapter:
            # 1. Isolated config path check
            actual_cfg = str(Path(base_adapter.config_dir).resolve())
            if actual_cfg not in ALLOWED_ISOLATED_CONFIG_DIRS:
                raise DrivePreconditionNotSupportedError(
                    f"Base adapter config_dir '{actual_cfg}' is not in authorized isolated configs: {ALLOWED_ISOLATED_CONFIG_DIRS}."
                )

            # 2. Keyring backend check
            if base_adapter.keyring_backend != "file":
                raise DrivePreconditionNotSupportedError(
                    f"Base adapter keyring_backend '{base_adapter.keyring_backend}' must be 'file'."
                )

            # 3. Connection & Scope check via live inspection
            conn = base_adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused before subfolder creation: connection check failed ({conn.diagnostic_message})."
                )
            if REQUIRED_DRIVE_SCOPE not in conn.granted_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused before subfolder creation: required scope '{REQUIRED_DRIVE_SCOPE}' missing."
                )
            unauthorized_scopes = [s for s in conn.granted_scopes if s not in ALLOWED_OAUTH_SCOPES]
            if unauthorized_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused before subfolder creation: unauthorized scope(s) present: {sorted(unauthorized_scopes)}. "
                    "Only exact allowlist (drive.file and openid/email/profile/userinfo) is permitted."
                )

            # 4. Identity check: must have independently configured authorized account
            if not self.authorized_account:
                raise DrivePreconditionNotSupportedError(
                    "Real Drive execution refused before subfolder creation: no authorized showcase account independently configured. "
                    "Authorization cannot be derived from adapter intended_account."
                )
            if not base_adapter.intended_account or base_adapter.intended_account.strip().lower() != self.authorized_account.strip().lower():
                raise DrivePreconditionNotSupportedError(
                    "Real Drive execution refused before subfolder creation: account identity does not match authorized showcase account "
                    f"(adapter intended_account does not match runner authorized_account)."
                )

            # 5. Parent folder existence & type check on Drive
            try:
                parent_info = base_adapter._execute_gws_command([
                    base_adapter.bin_path,
                    "drive",
                    "files",
                    "get",
                    "--params",
                    json.dumps({"fileId": PARENT_DEDICATED_FOLDER_ID, "fields": "id,name,mimeType,trashed"}),
                ])
            except Exception as e:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused before subfolder creation: unable to verify parent folder on Drive ({e})."
                )
            if parent_info.get("mimeType") != "application/vnd.google-apps.folder":
                raise DrivePreconditionNotSupportedError("Parent on Drive is not a folder.")
            if parent_info.get("trashed"):
                raise DrivePreconditionNotSupportedError("Parent folder on Drive is trashed.")

        elif adapter_type is MockDriveAdapter:
            # Mock adapter checks for offline tests
            conn = base_adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError("Mock Drive adapter is disconnected or account unverified.")
            if self.authorized_account and base_adapter.account_identity != self.authorized_account:
                raise DrivePreconditionNotSupportedError(
                    "Mock Drive execution refused before subfolder creation: account identity does not match authorized showcase account."
                )

    def create_trial_subfolder(self, base_adapter: BaseDriveAdapter, confirm_showcase_authorization: bool = False) -> Tuple[str, str, BaseDriveAdapter]:
        """Create a dedicated, verified clean trial subfolder under parent dedicated folder.
        
        Durably latches intent before create so an uncertain outcome or subsequent invocation
        cannot automatically create another folder on Drive.
        """
        if type(base_adapter) is BoundedGWSDriveAdapter:
            if confirm_showcase_authorization is not True:
                raise DrivePreconditionNotSupportedError("Explicit showcase authorization is required before live folder creation.")
            # Direct callers must satisfy the same authorization as run().
            self.validate_base_adapter_authorization(base_adapter)
        creation_latch_file = self.local_state_root / ".live-trial-subfolder-creation-latch.json"
        if creation_latch_file.is_file():
            try:
                latch_info = json.loads(creation_latch_file.read_text(encoding="utf-8"))
            except Exception:
                latch_info = {"status": "UNREADABLE"}
            raise StorageInconsistentError(
                f"Prior trial subfolder creation latch detected at '{creation_latch_file}' (status: {latch_info.get('status')}). "
                "Refusing automatic subfolder creation on subsequent invocation to prevent orphaned folders on Drive. "
                "Manual operator review required."
            )

        trial_name = f"fictional-trial-{uuid.uuid4().hex[:8]}"

        # Durably record intent BEFORE calling create_subfolder on Drive
        intent_data = {
            "status": "IN_PROGRESS",
            "trial_name": trial_name,
            "parent_dedicated_folder_id": PARENT_DEDICATED_FOLDER_ID,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "adapter_type": type(base_adapter).__name__,
        }
        _create_exclusive_latch(creation_latch_file, intent_data)

        try:
            if type(base_adapter) is BoundedGWSDriveAdapter:
                # Verify base adapter is connected to authorized parent
                if base_adapter.dedicated_folder_id != PARENT_DEDICATED_FOLDER_ID:
                    raise DrivePreconditionNotSupportedError(
                        f"Base adapter dedicated_folder_id '{base_adapter.dedicated_folder_id}' is not parent '{PARENT_DEDICATED_FOLDER_ID}'."
                    )
                trial_adapter = base_adapter.create_subfolder(trial_name)
                trial_folder_id = trial_adapter.dedicated_folder_id

                # Verify subfolder is clean (0 files)
                files = trial_adapter.list_files()
                if len(files) > 0:
                    raise StorageInconsistentError(
                        f"Newly created trial subfolder '{trial_name}' ({trial_folder_id}) is not clean ({len(files)} files found)."
                    )
                success_data = {
                    "status": "VERIFIED_CREATED",
                    "trial_name": trial_name,
                    "trial_folder_id": trial_folder_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                _atomic_durable_write(creation_latch_file, json.dumps(success_data, indent=2))
                return trial_name, trial_folder_id, trial_adapter
            elif type(base_adapter) is MockDriveAdapter:
                mock_subfolder = base_adapter.create_subfolder(trial_name)
                parent_fid = base_adapter.dedicated_folder_id or PARENT_DEDICATED_FOLDER_ID
                mock_subfolder.folders[mock_subfolder.dedicated_folder_id]["parent_id"] = parent_fid
                trial_folder_id = mock_subfolder.dedicated_folder_id
                # Update latch to VERIFIED_CREATED on success
                success_data = {
                    "status": "VERIFIED_CREATED",
                    "trial_name": trial_name,
                    "trial_folder_id": trial_folder_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                _atomic_durable_write(creation_latch_file, json.dumps(success_data, indent=2))
                return trial_name, mock_subfolder.dedicated_folder_id, mock_subfolder
            else:
                raise DrivePreconditionNotSupportedError(
                    f"Unsupported base adapter type '{type(base_adapter).__name__}'."
                )
        except Exception as exc:
            uncertain_data = {
                "status": "UNCERTAIN_CREATION_FAILED",
                "trial_name": trial_name,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            try:
                _atomic_durable_write(creation_latch_file, json.dumps(uncertain_data, indent=2))
            except Exception:
                pass
            raise

    def run(
        self,
        confirm_showcase_authorization: bool = False,
    ) -> Dict[str, Any]:
        """Run the bounded live trial."""
        # Step 0: Reject mismatched adapter/mode before confirmation check or any I/O
        if self.base_adapter is not None:
            if self.use_mock and type(self.base_adapter) is not MockDriveAdapter:
                raise DrivePreconditionNotSupportedError(
                    f"Adapter mode mismatch: use_mock=True but supplied base_adapter is "
                    f"'{type(self.base_adapter).__name__}' (expected MockDriveAdapter). Refused before any I/O."
                )
            if not self.use_mock and type(self.base_adapter) is not BoundedGWSDriveAdapter:
                raise DrivePreconditionNotSupportedError(
                    f"Adapter mode mismatch: use_mock=False but supplied base_adapter is "
                    f"'{type(self.base_adapter).__name__}' (expected BoundedGWSDriveAdapter). Refused before any I/O."
                )

        if not confirm_showcase_authorization and not self.use_mock:
            raise DrivePreconditionNotSupportedError(
                "Live Drive trial execution refused: confirm_showcase_authorization=True is required "
                "to proceed with real Google Drive mutations in the dedicated test folder."
            )

        if not self.use_mock:
            self.authorized_account = resolve_showcase_authorized_account(
                explicit_account=self.authorized_account,
                config_dir=self.config_dir,
                use_mock=False,
            )

        results: Dict[str, Any] = {
            "status": "RUNNING",
            "is_mock": self.use_mock,
            "parent_folder_id": PARENT_DEDICATED_FOLDER_ID,
            "config_dir": ISOLATED_CONFIG_DIR,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "steps": {},
            "file_audit": {},
            "disclosures": [
                "Immutability on Google Drive is an application writer convention, not a cloud storage guarantee.",
                "Drive API / GWS CLI does not provide atomic CAS or linearizable distributed locking.",
                "Coordination is limited to macOS advisory flock on local_state_dir.",
                "The in-memory quota counts successful transactions per authority instance; it does not coordinate other instances, processes or out-of-band Drive writers.",
                "Local file lock (OS flock) coordinates only processes sharing the same local state filesystem; it provides no cross-machine or cloud distributed concurrency guarantees.",
                "Empty listing following create timeout remains UNKNOWN; automatic retries are disabled.",
                "Automated recovery from interrupted promotion remains disabled; storage fails closed.",
                "All memory card data and email references are strictly fictional (Project Aurora).",
                "Simulated approvals are unkeyed test artifacts and do not constitute actual human authorization.",
            ],
        }

        # Step 1: Base adapter initialization
        base_adapter = self._init_base_adapter()

        # Step 2: Strict pre-mutation authorization check:
        # All real-account, identity, config, and parent authorization checks occur
        # BEFORE create_trial_subfolder or ANY mutation on Drive.
        # If reliable identity cannot be established, refuses before folder creation.
        self.validate_base_adapter_authorization(base_adapter)

        # Step 3: Connection check recording
        conn = base_adapter.check_connection()
        if not conn.is_connected:
            raise RuntimeError(f"Connection check failed: {conn.diagnostic_message}")
        results["steps"]["step1_connection_check"] = {
            "is_connected": conn.is_connected,
            "auth_method": conn.auth_method,
            "scopes": conn.granted_scopes,
        }

        # Step 4: Create dedicated trial subfolder (ONLY reached if authorization fully verified)
        trial_name, trial_folder_id, trial_adapter = self.create_trial_subfolder(base_adapter, confirm_showcase_authorization=confirm_showcase_authorization)
        results["steps"]["step2_create_subfolder"] = {
            "trial_subfolder_name": trial_name,
            "trial_subfolder_id": trial_folder_id,
        }

        # Step 3: Initialize trial context and authority
        local_state_dir = self.local_state_root / f".live-trial-state-{trial_name}"
        local_state_dir.mkdir(parents=True, exist_ok=True)

        trial_context = FictionalLiveTrialContext(
            trial_subfolder_name=trial_name,
            trial_subfolder_id=trial_folder_id,
            is_authorized=True,
            max_transactions=MAX_TRIAL_TRANSACTIONS,
            authorized_account=self.authorized_account,
        )

        authority = BoundedLiveTrialAuthority(
            local_state_dir=local_state_dir,
            adapter=trial_adapter,
            trial_context=trial_context,
            drive_folder_name=trial_name,
        )
        results["steps"]["step3_authority_init"] = {
            "local_state_dir": local_state_dir.name,
            "trial_subfolder_id": trial_folder_id,
        }

        # Step 4: Transaction 1 - Create synthetic card okf-0001
        card1 = get_synthetic_fixture_card_1()
        prop1 = Proposal(
            proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
            action_type="create",
            target_card_id=None,
            proposed_card=card1,
            reason="Initial milestone record creation for Project Aurora baseline.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop1.approve(approver="simulated_reviewer", is_simulated=True)
        tx1_res = authority.execute_transaction(prop1, actor="antigravity_trial")
        results["steps"]["step4_tx1_create"] = tx1_res

        # Step 5: Read back card 1 with provenance directly from Drive
        read1 = authority.read_card_with_provenance("okf-0001")
        if not read1 or not read1.get("card"):
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 5 readback failed: card 'okf-0001' could not be read back from Drive.")
        if read1["card"].get("id") != "okf-0001":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 5 readback failed: expected card 'okf-0001', got '{read1['card'].get('id')}'.")
        if read1.get("status") != CardStatus.ACTIVE.value:
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 5 readback failed: expected status 'ACTIVE', got '{read1.get('status')}'.")
        if read1["card"].get("revision") != 1:
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 5 readback failed: expected revision 1, got {read1['card'].get('revision')}.")
        if read1.get("predecessor_link_state") != "none_recorded":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 5 readback failed: expected predecessor 'none_recorded', got '{read1.get('predecessor_link_state')}'.")
        if read1.get("approval_provenance", {}).get("classification") != "simulated_test_approval":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 5 readback failed: approval classification must be 'simulated_test_approval', got '{read1.get('approval_provenance', {}).get('classification')}'.")
        if read1.get("approval_provenance", {}).get("is_simulated") is not True:
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 5 readback failed: expected is_simulated=True.")
        if read1.get("approval_provenance", {}).get("is_verified_approval") is not False:
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 5 readback failed: simulated approval cannot be labeled as verified approval.")
        if read1.get("approval_provenance", {}).get("is_verified_human_authorization") is not False:
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 5 readback failed: approval misclassified as verified human authorization.")

        results["steps"]["step5_read1_provenance"] = {
            "card_id": read1["card"]["id"],
            "status": read1["status"],
            "revision": read1["card"]["revision"],
            "predecessor_link_state": read1["predecessor_link_state"],
            "snapshot_sequence": read1["snapshot_sequence"],
            "snapshot_digest": read1["snapshot_digest"],
            "approval_classification": read1.get("approval_provenance", {}).get("classification"),
            "is_verified_approval": read1.get("approval_provenance", {}).get("is_verified_approval"),
            "is_verified_human_authorization": read1.get("approval_provenance", {}).get("is_verified_human_authorization"),
        }

        # Check cleanup completion immediately after Transaction 1:
        # If an indeterminate cleanup mutation timeout or error occurred during tx1,
        # STOP immediately! No additional deletes or transactions (Transaction 2) may proceed after uncertain outcome.
        if not tx1_res.get("cleanup_complete", True):
            final_files = trial_adapter.list_files()
            results["file_audit"] = {
                "total_files": len(final_files),
                "files": {
                    f.name: {
                        "file_id": f.file_id,
                        "mime_type": f.mime_type,
                        "size_bytes": f.size_bytes,
                    }
                    for f in sorted(final_files, key=lambda x: x.name)
                },
            }
            edits = authority.detect_external_edits(trial_folder_id)
            results["cleanup_complete"] = False
            results["uncleaned_staged_files"] = tx1_res.get("uncleaned_staged_files", [])
            results["cleanup_deficits"] = edits.get("cleanup_deficits", [])
            results["status"] = "PARTIAL"
            results["stopped_reason"] = "cleanup_mutation_failed_after_tx1"
            results["completed_at"] = datetime.now(timezone.utc).isoformat()
            return results

        # Step 6: Transaction 2 - Supersede okf-0001 with okf-0002
        card2 = get_synthetic_fixture_card_2()
        prop2 = Proposal(
            proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
            action_type="supersede",
            target_card_id="okf-0001",
            proposed_card=card2,
            expected_revision=1,
            reason="Reschedule Project Aurora milestone per executive committee alignment.",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        prop2.approve(approver="simulated_reviewer", is_simulated=True)
        tx2_res = authority.execute_transaction(prop2, actor="antigravity_trial")
        results["steps"]["step6_tx2_supersede"] = tx2_res

        # Step 7: Provenance readback of both cards
        read2 = authority.read_card_with_provenance("okf-0002")
        read1_post = authority.read_card_with_provenance("okf-0001")

        if not read2 or not read2.get("card"):
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 7 readback failed: card 'okf-0002' could not be read back from Drive.")
        if read2["card"].get("id") != "okf-0002":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: expected card 'okf-0002', got '{read2['card'].get('id')}'.")
        if read2.get("status") != CardStatus.ACTIVE.value:
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: card 2 expected status 'ACTIVE', got '{read2.get('status')}'.")
        if read2["card"].get("revision") != 1:
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: card 2 expected revision 1, got {read2['card'].get('revision')}.")
        if read2.get("predecessor_link_state") != "available":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: card 2 expected predecessor link 'available', got '{read2.get('predecessor_link_state')}'.")
        if not read2.get("predecessor_card") or read2["predecessor_card"].get("id") != "okf-0001":
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 7 readback failed: card 2 predecessor card id is not 'okf-0001'.")
        if read2.get("approval_provenance", {}).get("classification") != "simulated_test_approval":
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 7 readback failed: card 2 approval classification must be 'simulated_test_approval'.")

        if not read1_post or not read1_post.get("card"):
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 7 readback failed: card 'okf-0001' could not be read back from Drive.")
        if read1_post["card"].get("id") != "okf-0001":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: expected card 'okf-0001', got '{read1_post['card'].get('id')}'.")
        if read1_post.get("status") != CardStatus.SUPERSEDED.value:
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: card 1 expected status 'SUPERSEDED', got '{read1_post.get('status')}'.")
        if read1_post.get("successor_link_state") != "available":
            results["status"] = "FAILED"
            raise StorageInconsistentError(f"Step 7 readback failed: card 1 expected successor link 'available', got '{read1_post.get('successor_link_state')}'.")
        if not read1_post.get("successor_card") or read1_post["successor_card"].get("id") != "okf-0002":
            results["status"] = "FAILED"
            raise StorageInconsistentError("Step 7 readback failed: card 1 successor card id is not 'okf-0002'.")

        results["steps"]["step7_read2_provenance"] = {
            "card_id": read2["card"]["id"],
            "status": read2["status"],
            "revision": read2["card"]["revision"],
            "predecessor_link_state": read2["predecessor_link_state"],
            "predecessor_card_id": read2["predecessor_card"]["id"] if read2.get("predecessor_card") else None,
            "snapshot_sequence": read2["snapshot_sequence"],
        }
        results["steps"]["step7_read1_post_provenance"] = {
            "card_id": read1_post["card"]["id"],
            "status": read1_post["status"],
            "revision": read1_post["card"]["revision"],
            "successor_link_state": read1_post["successor_link_state"],
            "successor_card_id": read1_post["successor_card"]["id"] if read1_post.get("successor_card") else None,
            "snapshot_sequence": read1_post["snapshot_sequence"],
        }

        # Step 8: Final Drive listing and file audit
        final_files = trial_adapter.list_files()
        results["file_audit"] = {
            "total_files": len(final_files),
            "files": {
                f.name: {
                    "file_id": f.file_id,
                    "mime_type": f.mime_type,
                    "size_bytes": f.size_bytes,
                }
                for f in sorted(final_files, key=lambda x: x.name)
            },
        }

        # Step 9: Verify transaction cleanup status
        # If staged file cleanup failed during commit, do NOT report PASSED.
        # Report PARTIAL (or FAILED), record uncleaned files and deficits, and preserve
        # the committed state, step receipts, and audit evidence WITHOUT unsafe retry.
        tx1_cleanup = tx1_res.get("cleanup_complete", True)
        tx2_cleanup = tx2_res.get("cleanup_complete", True)
        all_cleanup_complete = tx1_cleanup and tx2_cleanup

        edits = authority.detect_external_edits(trial_folder_id)
        cleanup_deficits = edits.get("cleanup_deficits", [])

        results["cleanup_complete"] = all_cleanup_complete and len(cleanup_deficits) == 0
        if not results["cleanup_complete"]:
            uncleaned = []
            uncleaned.extend(tx1_res.get("uncleaned_staged_files", []))
            uncleaned.extend(tx2_res.get("uncleaned_staged_files", []))
            for deficit in cleanup_deficits:
                if deficit not in uncleaned:
                    uncleaned.append(deficit)
            results["uncleaned_staged_files"] = uncleaned
            results["cleanup_deficits"] = cleanup_deficits
            results["status"] = "PARTIAL"
        else:
            results["status"] = "PASSED"

        results["completed_at"] = datetime.now(timezone.utc).isoformat()
        return results


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Run bounded fictional-data Google Drive live trial.")
    parser.add_argument(
        "--confirm-showcase-authorization",
        action="store_true",
        help="Explicit confirmation to execute real Google Drive mutations in the dedicated showcase test folder.",
    )
    parser.add_argument(
        "--use-mock",
        action="store_true",
        help="Run against in-memory MockDriveAdapter instead of real Drive API (offline verification).",
    )
    parser.add_argument(
        "--authorized-account",
        type=str,
        default=None,
        help="Explicitly authorized showcase account for real Drive operations.",
    )
    parser.add_argument(
        "--output-receipt",
        type=str,
        default="",
        help="Path to save execution receipt JSON.",
    )
    args = parser.parse_args()

    runner = FictionalLiveTrialRunner(use_mock=args.use_mock)
    res = runner.run(confirm_showcase_authorization=args.confirm_showcase_authorization)
    print(json.dumps(res, indent=2))
    if args.output_receipt:
        out_p = Path(args.output_receipt).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, indent=2), encoding="utf-8")
        print(f"Receipt saved to {out_p}")
