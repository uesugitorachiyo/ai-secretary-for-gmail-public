"""Narrowly scoped live trial authority and runner for Practical AI Secretary on Google Drive.

BOUNDARIES & SAFETY INVARIANTS:
1. Isolated Showcase Account & Config Only:
   - Enforces GOOGLE_WORKSPACE_CLI_CONFIG_DIR matching ISOLATED_CONFIG_DIR_VERIFICATION.
   - Enforces GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file.
   - Trial entry points require configured isolated credentials; direct caller configuration remains a responsibility.
   - Preflights the drive.file and openid/email/profile scope allowlist; later GWS requests are not bound to that check.
   - The fixed demo does not call Gmail, Docs or Sheets; arbitrary callers must not provide real data.
   - Selected authentication diagnostics are redacted; other content and external logs are not universally sanitized.

2. Fresh Dedicated Test Subfolder Only:
   - Dedicated parent folder: PARENT_DEDICATED_FOLDER_ID (okf-phase2-test-0e1758feeaa9).
   - The runner targets a dedicated subfolder (fictional-trial-sec-[0-9a-f]{6,8}).
   - A pre-mutation parent check is not atomic with later Drive mutations or external reparenting.
   - Subfolder is NOT deleted after trial to allow subsequent restart readback verification.

3. Fictional Secretary Data Only:
   - The fixed demo uses fictional cards and events; heuristics cannot prove arbitrary content fictional.
   - Source references must be FICTIONAL_UNVERIFIED and the card verified_at must be None.
   - Source origins must use allowed .test/.example domains or designated chat labels.
   - The fixed demo does not intentionally persist full message bodies; direct proposal bodies are caller-controlled.
   - Card payload sizes bounded (at most 10 KiB).
   - Selected credential patterns are rejected; this is not comprehensive secret or personal-data detection.

4. Minimized Transaction Quota:
   - Up to 4 successful transactions per authority instance; separate instances are uncoordinated.

5. Fail-Closed on Uncertainty:
   - Network errors, timeouts, or API discrepancies halt execution immediately.
   - Advisory flock coordinates cooperating transactions sharing local state, not external Drive writers.
   - Indeterminate state latch prevents automatic retry or uninspected execution.
"""

import os
import threading
import tempfile
import re
import sys
import json
import uuid
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import dataclass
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
from .mailbox import FictionalEmailMessage, FictionalMailbox
from .extractor import RuleBasedEmailExtractor
from .secretary import AISecretary
from .live_trial import (
    PARENT_DEDICATED_FOLDER_ID,
    ISOLATED_CONFIG_DIR_VERIFICATION,
    ISOLATED_CONFIG_DIR_DESKTOP,
    ALLOWED_ISOLATED_CONFIG_DIRS,
    REQUIRED_DRIVE_SCOPE,
    resolve_showcase_authorized_account,
    FictionalLiveTrialRunner,
    _create_exclusive_latch,
)

MAX_SECRETARY_LIVE_TRANSACTIONS = 4
SECRETARY_SUBFOLDER_RE = re.compile(r"^fictional-trial-sec-[0-9a-f]{6,8}$")
MAX_CARD_PAYLOAD_BYTES = 10240

FORBIDDEN_CONTENT_PATTERNS = [
    re.compile(r"\bclient_secret\b", re.IGNORECASE),
    re.compile(r"\baccess_token\b", re.IGNORECASE),
    re.compile(r"\brefresh_token\b", re.IGNORECASE),
    re.compile(r"\bprivate_key\b", re.IGNORECASE),
    re.compile(r"\bBearer\s+[a-zA-Z0-9_\-\.]+", re.IGNORECASE),
    re.compile(r"\bpassword\s*[:=]\s*\S+", re.IGNORECASE),
]


def validate_fictional_secretary_proposal(proposal: Proposal, actor: str = "ai_secretary_live") -> None:
    """Apply trial preconditions; no heuristic proves arbitrary content is fictional.

    Checks:
    - Concrete types: type(proposal) is Proposal, type(card) is MemoryCard.
    - Proposal and Card IDs follow valid identifier regex.
    - Approval is verified and classified as 'routine_ai_managed' or 'simulated_test_approval'.
    - Source references are FICTIONAL_UNVERIFIED; card verified_at is None.
    - Origin domains are strictly fictional (.test, .example, or internal chat origins).
    - Payload size is bounded (at most 10 KiB).
    - Selected secret patterns are rejected; other sensitive data may pass.
    - Action type consistency (create has no supersedes, supersede matches target).
    """
    if type(proposal) is not Proposal:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: exact concrete Proposal type required (got {type(proposal).__name__})."
        )
    card = proposal.proposed_card
    if type(card) is not MemoryCard:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: card must be exact concrete MemoryCard type (got {type(card).__name__})."
        )

    # 1. Identifier format checks
    if not isinstance(proposal.proposal_id, str) or not re.fullmatch(r"prop-[0-9a-zA-Z_-]{1,32}", proposal.proposal_id):
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: proposal_id '{proposal.proposal_id}' must match 'prop-[0-9a-zA-Z_-]{{1,32}}'."
        )
    if not isinstance(card.id, str) or not re.fullmatch(r"okf-[0-9a-zA-Z_-]{1,32}", card.id):
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: card id '{card.id}' must match 'okf-[0-9a-zA-Z_-]{{1,32}}'."
        )

    # 2. Approval verification
    if not proposal.is_approved or not proposal.is_verified_approval():
        raise UnapprovedWriteError(
            f"Proposal rejected: Proposal '{proposal.proposal_id}' lacks verified approval."
        )
    classification = proposal.get_approval_classification()
    if classification not in ("routine_ai_managed", "simulated_test_approval"):
        raise UnapprovedWriteError(
            f"Proposal rejected: classification '{classification}' is not authorized for live trial. "
            "Only 'routine_ai_managed' and 'simulated_test_approval' are permitted."
        )
    if classification == "routine_ai_managed":
        if not proposal.approval_record or proposal.approval_record.is_simulated is not False:
            raise UnapprovedWriteError("routine_ai_managed requires is_simulated=False.")
    elif classification == "simulated_test_approval":
        if not proposal.approval_record or proposal.approval_record.is_simulated is not True:
            raise UnapprovedWriteError("simulated_test_approval requires is_simulated=True.")

    # 3. Action type & supersession invariants
    if proposal.action_type == "create":
        if proposal.target_card_id is not None:
            raise DrivePreconditionNotSupportedError("Create proposal must not have target_card_id.")
        if card.supersedes is not None:
            raise DrivePreconditionNotSupportedError("Create proposal card must not specify supersedes.")
        if card.revision != 1:
            raise DrivePreconditionNotSupportedError(f"Create card must have revision 1, got {card.revision}.")
    elif proposal.action_type == "supersede":
        if not proposal.target_card_id:
            raise DrivePreconditionNotSupportedError("Supersede proposal must specify target_card_id.")
        if card.supersedes != proposal.target_card_id:
            raise DrivePreconditionNotSupportedError(
                f"Supersede target mismatch: proposal specifies '{proposal.target_card_id}', card has '{card.supersedes}'."
            )
        if proposal.expected_revision is None or card.revision <= proposal.expected_revision:
            raise DrivePreconditionNotSupportedError("Supersede revision must advance prior revision.")
    else:
        raise DrivePreconditionNotSupportedError(f"Unsupported action_type '{proposal.action_type}'.")

    # 4. Source reference invariants (Strict Fictional Status)
    if card.verified_at is not None:
        raise DrivePreconditionNotSupportedError(
            f"Proposal rejected: card '{card.id}' verified_at must be None for fictional sources."
        )
    if not card.source_refs:
        raise DrivePreconditionNotSupportedError("Proposal rejected: card must have at least one source_ref.")
    for sref in card.source_refs:
        if sref.verification_state != SourceVerificationState.FICTIONAL_UNVERIFIED:
            raise DrivePreconditionNotSupportedError(
                f"Proposal rejected: source_ref '{sref.ref_id}' verification_state must be FICTIONAL_UNVERIFIED, "
                f"got '{sref.verification_state}'."
            )
        # Check fictional origin
        origin = sref.origin.lower()
        address = re.fullmatch(r"(?:[^<>\r\n]*<)?[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@([a-z0-9.-]+)>?", origin)
        domain = address.group(1) if address else origin
        is_fictional = (
            bool(re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:test|example)", domain))
            or origin in ("user_in_chat", "user_conversational_correction", "ai_secretary_test", "engineering-lead", "program-manager")
        )
        if not is_fictional:
            raise DrivePreconditionNotSupportedError(
                "Proposal rejected: source_ref origin does not conform to fictional domain (.test/.example) "
                "or recognized chat origin. Refusing write with potential real email origin."
            )

    # 5. Payload size and forbidden content check
    rendered = card.render_markdown()
    payload_bytes = rendered.encode("utf-8")
    if len(payload_bytes) > MAX_CARD_PAYLOAD_BYTES:
        raise DrivePreconditionNotSupportedError(
            f"Proposal card payload ({len(payload_bytes)} bytes) exceeds maximum limit ({MAX_CARD_PAYLOAD_BYTES} bytes)."
        )

    for pat in FORBIDDEN_CONTENT_PATTERNS:
        if pat.search(rendered) or pat.search(proposal.reason):
            raise DrivePreconditionNotSupportedError(
                f"Proposal rejected: potential credential or secret pattern matched ({pat.pattern})."
            )


class BoundedSecretaryLiveAuthority(SingleMacDriveAuthority):
    """Authority for executing practical AI secretary scenarios against a dedicated test subfolder on Google Drive."""

    def __init__(
        self,
        local_state_dir: Union[str, Path],
        adapter: BaseDriveAdapter,
        trial_subfolder_id: str,
        trial_subfolder_name: str,
        parent_folder_id: str = PARENT_DEDICATED_FOLDER_ID,
        config_dir: str = ISOLATED_CONFIG_DIR_VERIFICATION,
        authorized_account: Optional[str] = None,
        max_transactions: int = MAX_SECRETARY_LIVE_TRANSACTIONS,
    ):
        if parent_folder_id != PARENT_DEDICATED_FOLDER_ID:
            raise DrivePreconditionNotSupportedError("Secretary trial parent does not match the dedicated parent.")
        if type(max_transactions) is not int or not 1 <= max_transactions <= MAX_SECRETARY_LIVE_TRANSACTIONS:
            raise DrivePreconditionNotSupportedError("Secretary trial transaction quota is invalid.")
        self.trial_subfolder_id = trial_subfolder_id
        self.trial_subfolder_name = trial_subfolder_name
        self.parent_folder_id = parent_folder_id
        self.config_dir = config_dir
        self.authorized_account = authorized_account
        self.max_transactions = max_transactions
        self._trial_tx_count = 0
        self._trial_mutex = threading.RLock()
        self.adapter = adapter

        self._validate_trial_preconditions()
        super().__init__(local_state_dir=local_state_dir, adapter=adapter, drive_folder_name=trial_subfolder_name)

    def _validate_trial_preconditions(self) -> None:
        """Validate adapter and folder boundaries before any operation."""
        adapter_type = type(self.adapter)
        if adapter_type not in (BoundedGWSDriveAdapter, MockDriveAdapter):
            raise DrivePreconditionNotSupportedError(
                f"BoundedSecretaryLiveAuthority strictly rejects adapter type '{adapter_type.__name__}'. "
                "Only concrete BoundedGWSDriveAdapter (or MockDriveAdapter for offline tests) is permitted."
            )

        if not SECRETARY_SUBFOLDER_RE.match(self.trial_subfolder_name):
            raise DrivePreconditionNotSupportedError(
                f"Invalid trial subfolder name '{self.trial_subfolder_name}'. Must match 'fictional-trial-sec-[0-9a-f]{{6,8}}'."
            )

        if adapter_type is BoundedGWSDriveAdapter:
            actual_cfg = str(Path(self.adapter.config_dir).resolve())
            if actual_cfg not in ALLOWED_ISOLATED_CONFIG_DIRS:
                raise DrivePreconditionNotSupportedError(
                    f"BoundedSecretaryLiveAuthority rejected: adapter config_dir '{actual_cfg}' "
                    f"is not in authorized isolated configs: {ALLOWED_ISOLATED_CONFIG_DIRS}."
                )
            if self.adapter.keyring_backend != "file":
                raise DrivePreconditionNotSupportedError(
                    f"BoundedSecretaryLiveAuthority rejected: adapter keyring_backend '{self.adapter.keyring_backend}' must be 'file'."
                )
            if self.adapter.dedicated_folder_id != self.trial_subfolder_id:
                raise DrivePreconditionNotSupportedError(
                    f"BoundedSecretaryLiveAuthority rejected: adapter dedicated_folder_id '{self.adapter.dedicated_folder_id}' "
                    f"does not match trial subfolder '{self.trial_subfolder_id}'."
                )

            # Query folder parentage on Drive
            cmd = [
                self.adapter.bin_path,
                "drive",
                "files",
                "get",
                "--params",
                json.dumps({"fileId": self.trial_subfolder_id, "fields": "id,name,mimeType,parents,trashed"}),
            ]
            try:
                info = self.adapter._execute_gws_command(cmd)
            except Exception as e:
                raise DrivePreconditionNotSupportedError(
                    f"Folder parentage verification failed: unable to query subfolder metadata ({e})."
                )
            if info.get("mimeType") != "application/vnd.google-apps.folder":
                raise DrivePreconditionNotSupportedError("Trial target on Drive is not a folder.")
            if info.get("name") != self.trial_subfolder_name:
                raise DrivePreconditionNotSupportedError("Trial subfolder name mismatch on Drive.")
            if info.get("trashed"):
                raise DrivePreconditionNotSupportedError("Trial subfolder on Drive is trashed.")
            parents = info.get("parents", [])
            if self.parent_folder_id not in parents:
                raise DrivePreconditionNotSupportedError(
                    f"Folder parentage verification failed: trial subfolder parent {parents} "
                    f"does not match authorized dedicated parent '{self.parent_folder_id}'."
                )

            # Verify authenticated showcase account identity
            if not self.authorized_account:
                raise DrivePreconditionNotSupportedError(
                    "Real Drive execution refused: authenticated showcase account identity is not configured."
                )
            conn = self.adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: connection check failed ({conn.diagnostic_message})."
                )
            if not self.adapter.intended_account or self.adapter.intended_account.strip().lower() != self.authorized_account.strip().lower():
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: adapter intended_account does not match trial authorized account."
                )

            if REQUIRED_DRIVE_SCOPE not in conn.granted_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: required scope '{REQUIRED_DRIVE_SCOPE}' missing."
                )
            unauthorized_scopes = [s for s in conn.granted_scopes if s not in ALLOWED_OAUTH_SCOPES]
            if unauthorized_scopes:
                raise DrivePreconditionNotSupportedError(
                    f"Real Drive execution refused: unauthorized scope(s) present: {sorted(unauthorized_scopes)}."
                )

        elif adapter_type is MockDriveAdapter:
            conn = self.adapter.check_connection()
            if not conn.is_connected or not conn.account_verified:
                raise DrivePreconditionNotSupportedError("Mock Drive adapter is disconnected or unverified.")

    def _execute_transaction_under_lock(
        self,
        proposal: Proposal,
        actor: str = "ai_secretary_live",
    ) -> Dict[str, Any]:
        """Execute transaction under OS flock with strict secretary boundaries applied."""
        # Serialize quota checking and updates for this authority instance.
        with self._trial_mutex:
            result = self._execute_serialized_trial(proposal, actor)
            result["trial_tx_count"] = self._trial_tx_count
            return result

    def _execute_serialized_trial(self, proposal: Proposal, actor: str) -> Dict[str, Any]:
        if self._is_latched_indeterminate or self.latch_file.is_file():
            raise StorageInconsistentError(
                "Authority is latched in an INDETERMINATE state due to a prior unconfirmed or "
                "interrupted transaction. Automatic retries and cleanup are strictly forbidden."
            )

        self._validate_trial_preconditions()

        if self._trial_tx_count >= self.max_transactions:
            raise DrivePreconditionNotSupportedError(
                f"BoundedSecretaryLiveAuthority transaction quota exceeded: maximum {self.max_transactions} permitted."
            )

        validate_fictional_secretary_proposal(proposal, actor=actor)
        result = super()._execute_transaction_under_lock(proposal, actor)
        self._trial_tx_count += 1
        return result

    def execute_transaction(
        self,
        proposal: Proposal,
        actor: str = "ai_secretary_live",
    ) -> Dict[str, Any]:
        """Execute secretary transaction and advance trial transaction counter."""
        result = self._execute_transaction_under_lock(proposal, actor)
        result["trial_subfolder_id"] = self.trial_subfolder_id
        return result


class SecretaryLiveTrialRunner:
    """Orchestrates an end-to-end practical AI secretary scenario on actual Google Drive."""

    def __init__(
        self,
        use_mock: bool = False,
        local_state_dir: Optional[Path] = None,
        authorized_account: Optional[str] = None,
        config_dir: Optional[str] = None,
    ):
        self.use_mock = use_mock
        self.config_dir = config_dir or ISOLATED_CONFIG_DIR_VERIFICATION
        self.local_state_dir = local_state_dir or Path(tempfile.mkdtemp(prefix="okf-sec-live-"))
        self.local_state_dir.mkdir(parents=True, exist_ok=True)

        if self.use_mock:
            self.authorized_account = authorized_account or "mock-secretary@example.test"
        else:
            self.authorized_account = resolve_showcase_authorized_account(
                explicit_account=authorized_account,
                config_dir=self.config_dir,
                use_mock=False,
            )

    def _init_base_adapter(self) -> BaseDriveAdapter:
        if self.use_mock:
            mock = MockDriveAdapter(
                account_identity=self.authorized_account,
                dedicated_folder_id=PARENT_DEDICATED_FOLDER_ID,
            )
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

    def create_dedicated_subfolder(self, base_adapter: BaseDriveAdapter, confirm_showcase_authorization: bool = False) -> Tuple[str, str, BaseDriveAdapter]:
        """Create a dedicated subfolder on Drive under PARENT_DEDICATED_FOLDER_ID.
        
        Durably records creation latch before mutation to prevent duplicate orphan folders.
        """
        if type(base_adapter) is BoundedGWSDriveAdapter:
            if confirm_showcase_authorization is not True:
                raise DrivePreconditionNotSupportedError("Explicit showcase authorization is required before live folder creation.")
            # Verify account, scope and parent before the first Drive mutation.
            verifier = FictionalLiveTrialRunner(
                base_adapter=base_adapter, use_mock=False,
                authorized_account=self.authorized_account, config_dir=self.config_dir,
                local_state_root=self.local_state_dir,
            )
            verifier.validate_base_adapter_authorization(base_adapter)
        latch_path = self.local_state_dir / ".secretary-live-subfolder-creation-latch.json"
        if latch_path.is_file():
            try:
                info = json.loads(latch_path.read_text(encoding="utf-8"))
            except Exception:
                info = {}
            if info.get("status") == "VERIFIED_CREATED" and info.get("trial_folder_id"):
                # Reuse existing subfolder from latch if already verified
                trial_name = info["trial_name"]
                trial_folder_id = info["trial_folder_id"]
                if type(base_adapter) is BoundedGWSDriveAdapter:
                    sub_adapter = BoundedGWSDriveAdapter(
                        dedicated_folder_id=trial_folder_id,
                        config_dir=self.config_dir,
                        keyring_backend="file",
                        intended_account=self.authorized_account,
                    )
                else:
                    sub_adapter = base_adapter
                return trial_name, trial_folder_id, sub_adapter
            raise StorageInconsistentError("Subfolder creation state is uncertain; inspect the existing latch before retrying.")

        trial_name = f"fictional-trial-sec-{uuid.uuid4().hex[:6]}"
        intent_data = {
            "status": "IN_PROGRESS",
            "trial_name": trial_name,
            "parent_dedicated_folder_id": PARENT_DEDICATED_FOLDER_ID,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        _create_exclusive_latch(latch_path, intent_data)

        try:
            if type(base_adapter) is BoundedGWSDriveAdapter:
                sub_adapter = base_adapter.create_subfolder(trial_name)
                trial_folder_id = sub_adapter.dedicated_folder_id
                success_data = {
                    "status": "VERIFIED_CREATED",
                    "trial_name": trial_name,
                    "trial_folder_id": trial_folder_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                _atomic_durable_write(latch_path, json.dumps(success_data, indent=2))
                return trial_name, trial_folder_id, sub_adapter
            elif type(base_adapter) is MockDriveAdapter:
                mock_sub = base_adapter.create_subfolder(trial_name)
                mock_sub.folders[mock_sub.dedicated_folder_id]["parent_id"] = PARENT_DEDICATED_FOLDER_ID
                trial_folder_id = mock_sub.dedicated_folder_id
                success_data = {
                    "status": "VERIFIED_CREATED",
                    "trial_name": trial_name,
                    "trial_folder_id": trial_folder_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                _atomic_durable_write(latch_path, json.dumps(success_data, indent=2))
                return trial_name, trial_folder_id, mock_sub
            else:
                raise DrivePreconditionNotSupportedError(f"Unsupported adapter type: {type(base_adapter)}")
        except Exception as exc:
            err_data = {
                "status": "UNCERTAIN_CREATION_FAILED",
                "trial_name": trial_name,
                "error": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            try:
                _atomic_durable_write(latch_path, json.dumps(err_data, indent=2))
            except Exception:
                pass
            raise

    def run_live_secretary_scenario(self, confirm_showcase_authorization: bool = False) -> Dict[str, Any]:
        """Execute the practical AI secretary scenario: initial memory and correction."""
        base_adapter = self._init_base_adapter()
        sub_name, sub_id, trial_adapter = self.create_dedicated_subfolder(base_adapter, confirm_showcase_authorization=confirm_showcase_authorization)

        # Initialize authority and secretary
        authority = BoundedSecretaryLiveAuthority(
            local_state_dir=self.local_state_dir,
            adapter=trial_adapter,
            trial_subfolder_id=sub_id,
            trial_subfolder_name=sub_name,
            parent_folder_id=PARENT_DEDICATED_FOLDER_ID,
            config_dir=self.config_dir,
            authorized_account=self.authorized_account,
        )
        secretary = AISecretary(authority, agent_name="ai_secretary_live")

        # Fictional message 1: Initial Apex Retail contract
        ref_time = datetime(2026, 11, 10, 18, 0, 0, tzinfo=timezone.utc)
        msg1 = FictionalEmailMessage(
            message_id="msg-sec-live-001",
            thread_id="thread-sec-live-apex",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="secretary-user@mybiz.test",
            subject="Contract Renewal Agreement - Apex Retail",
            date="2026-11-10T10:00:00Z",
            body=(
                "Hi team,\n"
                "Following up on our call yesterday: Apex Retail approves the contract renewal for our 12-month "
                "retainer at $4,500/month starting Dec 1, 2026.\n"
                "Best regards,\nAlice"
            ),
            labels=["INBOX"],
            is_sensitive=False,
        )

        mailbox_step1 = FictionalMailbox([msg1])
        receipt1 = secretary.ingest_mailbox(mailbox_step1, lookback_days=14, reference_time=ref_time)
        if not receipt1["created_cards"]:
            raise StorageInconsistentError("Step 1 failed: no card was created from message 1.")
        card1_id = receipt1["created_cards"][0]["card_id"]
        tx1_id = receipt1["created_cards"][0]["tx_id"]

        # Fictional message 2: Correction updating rate to $5,000/mo
        msg2 = FictionalEmailMessage(
            message_id="msg-sec-live-002",
            thread_id="thread-sec-live-apex",
            sender="Alice Vance <alice@apex-retail.test>",
            recipient="secretary-user@mybiz.test",
            subject="Re: Contract Renewal Agreement - Apex Retail - Revised Fee Addendum",
            date="2026-11-10T16:00:00Z",
            body=(
                "Hi team,\n"
                "Correction to our agreement: Our board approved the revised fee addendum for our 12-month "
                "retainer at $5,000/month starting Dec 15, 2026.\n"
                "Best regards,\nAlice"
            ),
            labels=["INBOX"],
            is_sensitive=False,
            updates_thread_id="thread-sec-live-apex",
            updates_card_id=card1_id,
        )

        mailbox_step2 = FictionalMailbox([msg2])
        receipt2 = secretary.ingest_mailbox(mailbox_step2, lookback_days=14, reference_time=ref_time)
        if not receipt2["superseded_cards"]:
            raise StorageInconsistentError("Step 2 failed: message 2 did not supersede card 1.")
        card2_id = receipt2["superseded_cards"][0]["successor_id"]
        tx2_id = receipt2["superseded_cards"][0]["tx_id"]

        # Inspect Drive storage directly
        drive_files = trial_adapter.list_files()
        snap = authority.get_active_snapshot()

        receipt = {
            "status": "COMPLETED",
            "storage_backend": secretary.storage_backend,
            "trial_subfolder_name": sub_name,
            "trial_subfolder_id": sub_id,
            "parent_dedicated_folder_id": PARENT_DEDICATED_FOLDER_ID,
            "local_state_dir": str(self.local_state_dir),
            "created_card_id": card1_id,
            "created_tx_id": tx1_id,
            "successor_card_id": card2_id,
            "successor_tx_id": tx2_id,
            "active_snapshot_sequence": snap["sequence"],
            "active_snapshot_digest": snap["digest"],
            "total_cards_in_snapshot": len(snap["cards"]),
            "drive_files_count": len(drive_files),
            "drive_files": [
                {"name": f.name, "file_id": f.file_id, "size_bytes": f.size_bytes}
                for f in drive_files
            ],
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
        return receipt
