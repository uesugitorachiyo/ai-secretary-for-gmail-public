"""Google Drive access adapter layer for OKF Shared Memory.

Provides:
- BaseDriveAdapter: Abstract contract for Drive operations
- GWSDriveAdapter: Real GWS CLI Drive adapter (fails closed without OAuth grant; implements full command construction)
- MockDriveAdapter: Isolated in-memory simulation for local reproducible tests
- DriveSyncWorkflow: Multi-file sync protocol with lease files, ETag checks, and fail-closed boundaries
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any, Tuple
from pathlib import Path
import os
import json
import uuid
import subprocess
import tempfile
import hashlib
import time

from .models import (
    MemoryCard,
    CardStatus,
    Proposal,
    UnapprovedWriteError,
    DriveAuthenticationRequiredError,
    DrivePreconditionFailedError,
    DrivePreconditionNotSupportedError,
    DriveLeaseConflictError,
    StorageInconsistentError,
)
from .gws_investigation import (
    check_gws_installed,
    check_gws_auth_status,
    run_gws_drive_dry_run,
)
from .auth_verifier import (
    GWSAuthVerifier,
    VerifiedTokenContext,
    GWSVerificationError,
    mask_email,
)


# Exact allowlist of OAuth scopes permitted in bounded isolated showcase trials.
# Any other scopes (e.g. broad drive, mail.google.com, drive.readonly, spreadsheets, etc.) are strictly rejected.
ALLOWED_OAUTH_SCOPES = frozenset({
    "https://www.googleapis.com/auth/drive.file",
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
})


@dataclass
class DriveFileInfo:
    file_id: str
    name: str
    mime_type: str
    etag: str
    modified_time: Optional[str] = None
    parent_id: Optional[str] = None
    size_bytes: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "mime_type": self.mime_type,
            "etag": self.etag,
            "modified_time": self.modified_time,
            "parent_id": self.parent_id,
            "size_bytes": self.size_bytes,
        }


def escape_drive_query_string(value: str) -> str:
    """Escape string literal for Google Drive API search query.
    
    In Drive queries, backslashes escape single quotes (\\') and backslashes (\\\\).
    Rejects control characters and newlines to prevent query injection or malformed requests.
    """
    if any(c in value for c in ("\x00", "\n", "\r", "\t")):
        raise ValueError(f"Drive query string contains invalid control characters: {repr(value)}")
    return value.replace("\\", "\\\\").replace("'", "\\'")


@dataclass
class DriveConnectionStatus:
    is_connected: bool
    auth_method: str  # "gws_cli", "mock", "none"
    account_identity: Optional[str]  # Fictional or sanitized placeholder
    granted_scopes: List[str]
    required_scope: str = "https://www.googleapis.com/auth/drive.file"
    is_mock: bool = False
    diagnostic_message: str = ""
    account_verified: bool = False  # Redacted boolean: True when authenticated token matches authorized account

    def to_dict(self) -> Dict[str, Any]:
        return {
            "is_connected": self.is_connected,
            "auth_method": self.auth_method,
            "granted_scopes": self.granted_scopes,
            "required_scope": self.required_scope,
            "is_mock": self.is_mock,
            "diagnostic_message": self.diagnostic_message,
            "account_verified": self.account_verified,
        }


class BaseDriveAdapter(ABC):
    @abstractmethod
    def check_connection(self) -> DriveConnectionStatus:
        """Check authentication, account identity, and scopes without initiating login."""
        pass

    @abstractmethod
    def get_or_create_root_folder(self, folder_name: str = "OKF-Memory") -> DriveFileInfo:
        """Get or create dedicated root folder in Drive."""
        pass

    @abstractmethod
    def find_root_folder(self, folder_name: str = "OKF-Memory") -> Optional[DriveFileInfo]:
        """Find dedicated root folder in Drive without creating it if absent (read-only safe)."""
        pass

    @abstractmethod
    def list_files(self, parent_id: Optional[str] = None, name_filter: Optional[str] = None) -> List[DriveFileInfo]:
        """List files in folder."""
        pass

    @abstractmethod
    def get_file_content(self, file_id: str) -> str:
        """Read text content of a Drive file."""
        pass

    @abstractmethod
    def create_file(
        self, name: str, content: str, parent_id: Optional[str] = None, mime_type: str = "text/markdown"
    ) -> DriveFileInfo:
        """Create a new file in Drive."""
        pass

    @abstractmethod
    def update_file(
        self, file_id: str, content: str, expected_etag: Optional[str] = None
    ) -> DriveFileInfo:
        """Update an existing file with optimistic concurrency ETag verification."""
        pass

    @abstractmethod
    def acquire_lease(self, lease_name: str, holder: str, ttl_seconds: int = 60) -> Dict[str, Any]:
        """Acquire a cooperative lease/lock file in the Drive root folder."""
        pass

    @abstractmethod
    def release_lease(self, lease_name: str, lease_token: str) -> bool:
        """Release cooperative lease file in Drive."""
        pass


class GWSDriveAdapter(BaseDriveAdapter):
    """Google Workspace CLI Drive adapter.
    
    Implements actual GWS CLI invocation with safe command construction.
    Strictly verifies credentials, account identity, and scopes. Without verified
    OAuth grant for the intended account and required scope, it fails closed with
    DriveAuthenticationRequiredError and reports exact diagnostic requirements
    without initiating OAuth or making unverified network calls.
    
    LIMITATION DISCLOSURE:
    1. Caller assertions (such as passing 'verified_account' or 'verified_scopes' strings)
       cannot prove account identity or effective OAuth scopes. Such assertions are not
       accepted as authorization proof; live operations cannot be enabled by caller assertions.
    2. 'drive.about.get' with fields="user" alone cannot prove scope grants: the Drive API
       About resource returns user identity (email, display name) but does NOT expose granted
       OAuth token scopes. Proof of granted scopes requires OAuth token introspection (e.g. tokeninfo)
       or inspecting actual OAuth token response metadata.
    3. GWS CLI does not expose HTTP request headers (such as 'If-Match' or 'If-None-Match').
       Conditional atomic updates (ETag checks) and atomic file leases cannot be guaranteed
       over GWS CLI. Live lease acquisition and unsafe live updates are strictly refused
       (raising DrivePreconditionNotSupportedError) to prevent undetected concurrent overwrites.
    4. Account identity and scopes cannot be inferred from credential presence alone (e.g. keyring / credentials.json).
       Unless a real authenticated verification path exists, check_connection fails closed.
    5. Missing modifiedTime timestamps remain None / unknown; local clock fallback is prohibited.
    6. GWS CLI download via '--output' requires paths resolving within the current working
       directory; paths outside CWD fail validation.
    7. All live mutation entry points (root-folder creation, file creation, updates, leases)
       fail closed until a real authenticated verification path is established.
    """
    def __init__(
        self,
        bin_path: Optional[str] = None,
        intended_account: Optional[str] = None,
        required_scope: str = "https://www.googleapis.com/auth/drive.file",
        verifier: Optional[GWSAuthVerifier] = None,
    ):
        self.installed_info = check_gws_installed()
        self.bin_path = bin_path or self.installed_info.get("binary_path") or "gws"
        self.intended_account = intended_account
        self.required_scope = required_scope
        self.verifier = verifier

    def check_connection(self) -> DriveConnectionStatus:
        if not self.installed_info.get("installed"):
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="none",
                account_identity=None,
                granted_scopes=[],
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message="gws CLI binary is not installed on PATH",
            )

        # Check if a verifier was supplied or if live auth_state contains full token verification data
        token_ctx = None
        auth_method = "none"
        if self.verifier:
            token_ctx = self.verifier.verify(
                intended_account=self.intended_account,
                required_scope=self.required_scope,
            )
            auth_method = token_ctx.auth_method
        else:
            auth_state = check_gws_auth_status()
            auth_method = auth_state.get("auth_method", "none")

            if auth_method == "none":
                return DriveConnectionStatus(
                    is_connected=False,
                    auth_method="none",
                    account_identity=None,
                    granted_scopes=[],
                    required_scope=self.required_scope,
                    is_mock=False,
                    diagnostic_message=(
                        "gws CLI is unauthenticated. Interactive human user consent is required. "
                        f"Prerequisite: run 'gws auth login --scopes {self.required_scope}' "
                        "in an interactive terminal."
                    ),
                )

            if auth_state.get("token_valid"):
                raw = auth_state.get("raw", auth_state)
                token_ctx = GWSAuthVerifier(bin_path=self.bin_path).verify(
                    intended_account=self.intended_account,
                    required_scope=self.required_scope,
                    synthetic_response=raw if raw.get("is_synthetic") else None,
                )

        if token_ctx:
            safe_context = token_ctx.to_dict()
            # STRICT GUARD: Live Drive operations are hard disabled.
            # Neither synthetic verifiers, caller assertions, nor preliminary status checks can enable them.
            if token_ctx.is_synthetic:
                return DriveConnectionStatus(
                    is_connected=False,
                    auth_method=safe_context["auth_method"],
                    account_identity=None,
                    granted_scopes=safe_context["granted_scopes"],
                    required_scope=self.required_scope,
                    is_mock=False,
                    diagnostic_message=(
                        "Synthetic verification response detected. Synthetic verification is for offline testing "
                        "only and cannot enable live Drive operations. Live operations fail closed."
                    ),
                )
            if token_ctx.is_verified:
                return DriveConnectionStatus(
                    is_connected=False,
                    auth_method=safe_context["auth_method"],
                    account_identity=None,
                    granted_scopes=safe_context["granted_scopes"],
                    required_scope=self.required_scope,
                    is_mock=False,
                    diagnostic_message=(
                        "ALL live Drive operations are hard disabled. Preliminary auth status metadata does not prove "
                        "that subsequent CLI subprocesses use the same token or that writes are concurrency-safe. "
                        "Caller assertions and synthetic verifiers cannot enable live operations."
                    ),
                )
            else:
                return DriveConnectionStatus(
                    is_connected=False,
                    auth_method=safe_context["auth_method"],
                    account_identity=None,
                    granted_scopes=safe_context["granted_scopes"],
                    required_scope=self.required_scope,
                    is_mock=False,
                    diagnostic_message=safe_context["diagnostic_message"],
                )

        # In authenticated state without verified token:
        # Credential presence alone (e.g. keyring / credentials.json) does NOT prove the account identity
        # or which OAuth scopes were granted. Furthermore, 'drive.about.get' with fields='user' only
        # returns user info and cannot prove granted OAuth scopes. Caller assertions cannot prove identity
        # or scopes. All live Drive operations fail closed until a real authenticated verification path
        # (such as OAuth tokeninfo inspection or token metadata verification) is established.
        return DriveConnectionStatus(
            is_connected=False,
            auth_method=auth_method,
            account_identity=None,
            granted_scopes=[],
            required_scope=self.required_scope,
            is_mock=False,
            diagnostic_message=(
                "Local GWS CLI credentials exist, but live account identity and granted OAuth scopes cannot be "
                "verified from local keyring/credentials state alone. Caller assertions cannot prove identity or scopes. "
                "In addition, 'drive.about.get' with fields='user' only returns user info and cannot prove granted OAuth scopes. "
                "All live Drive operations fail closed until a real authenticated verification path is established."
            ),
        )

    def _ensure_authenticated(self) -> None:
        status = self.check_connection()
        if not status.is_connected:
            raise DriveAuthenticationRequiredError(
                f"Drive operation blocked: {status.diagnostic_message}"
            )

    # Command builders for deterministic testing without credentials
    def build_list_command(
        self, parent_id: Optional[str] = None, name_filter: Optional[str] = None, dry_run: bool = False
    ) -> List[str]:
        cmd = [self.bin_path, "drive", "files", "list"]
        query_parts = ["trashed = false"]
        if parent_id:
            safe_parent = escape_drive_query_string(parent_id)
            query_parts.append(f"'{safe_parent}' in parents")
        if name_filter:
            safe_name = escape_drive_query_string(name_filter)
            query_parts.append(f"name = '{safe_name}'")
        q = " and ".join(query_parts)
        cmd.extend(["--params", json.dumps({"q": q})])
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def build_get_command(self, file_id: str, dry_run: bool = False) -> List[str]:
        cmd = [self.bin_path, "drive", "files", "get", "--params", json.dumps({"fileId": file_id})]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def build_download_command(self, file_id: str, output_path: str, dry_run: bool = False) -> List[str]:
        """Build GWS CLI command to download raw file media.
        
        Uses 'drive files get' with alt=media. GWS CLI validates that output_path
        must resolve within the current working directory; fails closed if outside.
        """
        resolved_out = Path(output_path).resolve()
        cwd = Path.cwd().resolve()
        try:
            resolved_out.relative_to(cwd)
        except ValueError:
            raise ValueError(
                f"GWS CLI requires download output_path to be within current directory ({cwd}). Got: {output_path}"
            )

        cmd = [
            self.bin_path,
            "drive",
            "files",
            "get",
            "--params",
            json.dumps({"fileId": file_id, "alt": "media"}),
            "--output",
            str(output_path),
        ]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def build_create_file_command(
        self,
        name: str,
        upload_path: str,
        parent_id: Optional[str] = None,
        mime_type: str = "text/markdown",
        dry_run: bool = False,
    ) -> List[str]:
        body: Dict[str, Any] = {"name": name}
        if parent_id:
            body["parents"] = [parent_id]
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "create",
            "--json",
            json.dumps(body),
            "--upload",
            upload_path,
            "--upload-content-type",
            mime_type,
        ]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def build_create_folder_command(
        self, name: str, parent_id: Optional[str] = None, dry_run: bool = False
    ) -> List[str]:
        body: Dict[str, Any] = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
        }
        if parent_id:
            body["parents"] = [parent_id]
        cmd = [self.bin_path, "drive", "files", "create", "--json", json.dumps(body)]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def build_update_file_command(
        self,
        file_id: str,
        upload_path: str,
        upload_content_type: str = "text/markdown",
        dry_run: bool = False,
    ) -> List[str]:
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "update",
            "--params",
            json.dumps({"fileId": file_id}),
            "--upload",
            upload_path,
            "--upload-content-type",
            upload_content_type,
        ]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def _execute_gws_command(self, cmd: List[str]) -> Dict[str, Any]:
        self._ensure_authenticated()
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 2:
            raise DriveAuthenticationRequiredError(
                f"GWS authentication error (exit code 2): {res.stderr.strip()}"
            )
        if res.returncode == 3:
            raise ValueError(f"GWS validation error (exit code 3): {res.stderr.strip()}")
        if res.returncode != 0:
            raise RuntimeError(f"GWS command failed with exit code {res.returncode}: {res.stderr.strip()}")
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            return {"raw_output": res.stdout}

    def find_root_folder(self, folder_name: str = "OKF-Memory") -> Optional[DriveFileInfo]:
        self._ensure_authenticated()
        # Search for existing folder
        list_cmd = self.build_list_command(name_filter=folder_name)
        data = self._execute_gws_command(list_cmd)

        if data.get("nextPageToken"):
            raise StorageInconsistentError(
                f"Drive list result truncated: more results exist (nextPageToken present) when searching for root folder '{folder_name}'. "
                f"Pagination required; failing closed to avoid duplicate or ambiguous root folders."
            )

        matching_folders = [
            f for f in data.get("files", [])
            if f.get("name") == folder_name and f.get("mimeType") == "application/vnd.google-apps.folder"
        ]

        if len(matching_folders) > 1:
            raise StorageInconsistentError(
                f"Ambiguous Drive state: found {len(matching_folders)} folders named '{folder_name}'. "
                f"Duplicate folder names in Drive violate single-root invariant; failing closed."
            )

        if len(matching_folders) == 1:
            f = matching_folders[0]
            return DriveFileInfo(
                file_id=f["id"],
                name=folder_name,
                mime_type="application/vnd.google-apps.folder",
                etag=f.get("etag", ""),
                modified_time=f.get("modifiedTime") or None,
            )
        return None

    def get_or_create_root_folder(self, folder_name: str = "OKF-Memory") -> DriveFileInfo:
        self._ensure_authenticated()
        existing = self.find_root_folder(folder_name)
        if existing:
            return existing

        # Create if not found
        create_cmd = self.build_create_folder_command(name=folder_name)
        created = self._execute_gws_command(create_cmd)
        return DriveFileInfo(
            file_id=created["id"],
            name=folder_name,
            mime_type="application/vnd.google-apps.folder",
            etag=created.get("etag", ""),
            modified_time=created.get("modifiedTime") or None,
        )

    def list_files(self, parent_id: Optional[str] = None, name_filter: Optional[str] = None) -> List[DriveFileInfo]:
        cmd = self.build_list_command(parent_id=parent_id, name_filter=name_filter)
        data = self._execute_gws_command(cmd)

        if not isinstance(data, dict):
            raise StorageInconsistentError(
                f"Drive file listing failed: expected JSON object from GWS CLI, got {type(data).__name__}."
            )
        if "error" in data:
            raise StorageInconsistentError(f"Drive file listing returned error: {data['error']}")
        if bool(data.get("nextPageToken")):
            raise StorageInconsistentError(
                "Drive file listing truncated: nextPageToken returned without pagination handling. "
                "Failing closed to prevent partial directory listings."
            )
        if "files" not in data:
            raise StorageInconsistentError(
                "Drive file listing response is missing required 'files' key."
            )
        files = data["files"]
        if not isinstance(files, list):
            raise StorageInconsistentError(
                f"Drive file listing 'files' field is not a list (got {type(files).__name__})."
            )

        if name_filter:
            name_matches = [f for f in files if f.get("name") == name_filter]
            if len(name_matches) > 1:
                raise StorageInconsistentError(
                    f"Ambiguous Drive state: found {len(name_matches)} files with identical name '{name_filter}'. "
                    f"Duplicate file names in Drive violate single-file invariant; failing closed."
                )

        result = []
        for f in files:
            result.append(
                DriveFileInfo(
                    file_id=f["id"],
                    name=f["name"],
                    mime_type=f.get("mimeType", "text/plain"),
                    etag=f.get("etag", ""),
                    modified_time=f.get("modifiedTime") or None,
                    parent_id=parent_id,
                    size_bytes=int(f.get("size", 0)),
                )
            )
        return result

    def get_file_content(self, file_id: str) -> str:
        with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", dir=".", prefix=".gws_dl_", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            cmd = self.build_download_command(file_id, output_path=tmp_path)
            self._execute_gws_command(cmd)
            return Path(tmp_path).read_bytes().decode("utf-8")
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def create_file(
        self, name: str, content: str, parent_id: Optional[str] = None, mime_type: str = "text/markdown"
    ) -> DriveFileInfo:
        self._ensure_authenticated()
        # gws --upload requires a local file path within the workspace
        tmp_dir = Path(".").resolve()
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=tmp_dir, prefix=".gws_upload_", delete=False, newline=""
        ) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        try:
            cmd = self.build_create_file_command(
                name=name, upload_path=tmp_path, parent_id=parent_id, mime_type=mime_type
            )
            res = self._execute_gws_command(cmd)
            return DriveFileInfo(
                file_id=res["id"],
                name=name,
                mime_type=mime_type,
                etag=res.get("etag", ""),
                modified_time=res.get("modifiedTime") or None,
                parent_id=parent_id,
                size_bytes=len(content.encode("utf-8")),
            )
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def update_file(
        self, file_id: str, content: str, expected_etag: Optional[str] = None
    ) -> DriveFileInfo:
        # Refuse live updates because GWS CLI cannot guarantee conditional concurrency (If-Match)
        raise DrivePreconditionNotSupportedError(
            "Conditional writes (If-Match / ETag) are not supported by the GWS CLI interface. "
            "Unsafe live updates are refused to prevent undetected concurrent overwrites."
        )

    def acquire_lease(self, lease_name: str, holder: str, ttl_seconds: int = 60) -> Dict[str, Any]:
        # Refuse live lease because GWS CLI cannot guarantee atomic file creation (If-None-Match)
        raise DrivePreconditionNotSupportedError(
            "Live Drive lease refused: GWS CLI does not support atomic conditional creation (e.g. If-None-Match: *). "
            "Cooperative leases cannot guarantee mutual exclusion over GWS CLI."
        )

    def release_lease(self, lease_name: str, lease_token: str) -> bool:
        raise DrivePreconditionNotSupportedError(
            "Live Drive lease release not supported over GWS CLI."
        )


class BoundedGWSDriveAdapter(BaseDriveAdapter):
    """Bounded experimental Google Drive adapter for authorized dedicated test folder.
    
    BOUNDARIES & SAFETY CONSTRAINTS:
    1. Folder checks compare the supplied parent or file metadata to dedicated_folder_id.
       The remote parent can change between a metadata check and a later read or mutation;
       these checks do not enforce an atomic server-side folder boundary.
    2. GWS_CONFIG_DIR and keyring backend are set from caller-provided configuration.
       Higher-level trial entry points verify their authorized isolated configuration;
       direct adapter construction is not itself an account or isolation guarantee.
    3. Direct methods do not enforce fictional content or filename restrictions and can operate
       on non-fictional data if the caller supplies it. Mutations
       preflight a configured account and scope, but GWS does not bind later requests to that check;
       callers remain responsible for isolation. No Gmail API is invoked here.
    4. GWS Update Limitation: GWS CLI 0.22.5 performs unconditional PATCH updates without
       conditional HTTP headers (If-Match / ETag). Authority transactions use a local advisory
       lock; direct methods do not. External writers remain uncoordinated.
    5. Selected authentication diagnostics are sanitized; callers must not assume that arbitrary
       card content, exceptions, logs, or custom verifier results are private.
    """

    def __init__(
        self,
        dedicated_folder_id: str,
        config_dir: str = "./.local-only-not-configured",
        keyring_backend: str = "file",
        bin_path: str = "gws",
        intended_account: Optional[str] = None,
        dry_run: bool = False,
        timeout_seconds: float = 30.0,
    ):
        self.dedicated_folder_id = dedicated_folder_id
        self.config_dir = Path(config_dir).resolve()
        self.keyring_backend = keyring_backend
        self.bin_path = bin_path
        self.intended_account = intended_account
        self.dry_run = dry_run
        self.timeout_seconds = float(timeout_seconds)
        self.is_mock = False
        self.is_bounded_experimental = True
        self.required_scope = "https://www.googleapis.com/auth/drive.file"

        if not self.config_dir.is_dir():
            raise DrivePreconditionNotSupportedError(
                f"Isolated GWS config directory '{self.config_dir}' does not exist."
            )
        if not (self.config_dir / "client_secret.json").is_file():
            raise DrivePreconditionNotSupportedError(
                f"client_secret.json missing from isolated config directory '{self.config_dir}'."
            )

    def _get_execution_env(self) -> Dict[str, str]:
        # Drop all inherited GOOGLE_WORKSPACE_CLI_* environment variables to isolate credentials
        env = {k: v for k, v in os.environ.items() if not k.startswith("GOOGLE_WORKSPACE_CLI_")}
        env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = str(self.config_dir)
        env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = self.keyring_backend
        return env

    def _execute_gws_command(self, cmd: List[str], retries: int = 2, is_mutation: bool = False) -> Dict[str, Any]:
        env = self._get_execution_env()
        # Strictly distinguish mutating commands (create, update, delete) from idempotent reads.
        # Mutating commands MUST NEVER be automatically retried on backend unavailable or timeout
        # to prevent duplicate file creation, ambiguous commit outcomes, or uncoordinated overwrite.
        mutating_verbs = {"create", "update", "delete"}
        cmd_is_mutation = is_mutation or any(verb in cmd for verb in mutating_verbs)
        if cmd_is_mutation:
            # The public experimental adapter must enforce its own preconditions;
            # callers do not all use the higher-level trial authority.
            if not self.intended_account:
                raise DrivePreconditionNotSupportedError("Mutation requires an independently configured account.")
            connection = self.check_connection()
            if not connection.is_connected or not connection.account_verified:
                raise DrivePreconditionNotSupportedError("Mutation refused: account identity could not be verified.")
            if self.required_scope not in connection.granted_scopes or any(
                scope not in ALLOWED_OAUTH_SCOPES for scope in connection.granted_scopes
            ):
                raise DrivePreconditionNotSupportedError("Mutation refused: granted scopes are not allowed.")
        effective_retries = 0 if cmd_is_mutation else retries

        for attempt in range(effective_retries + 1):
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=self.timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                if cmd_is_mutation:
                    raise StorageInconsistentError(
                        f"GWS CLI mutation timed out after {self.timeout_seconds}s. Mutation outcome is indeterminate; "
                        "further operations must fail closed."
                    ) from exc
                if attempt < effective_retries:
                    time.sleep(0.3 * (attempt + 1))
                    continue
                raise TimeoutError(f"GWS CLI read command timed out after {self.timeout_seconds}s.") from exc

            if res.returncode == 0:
                try:
                    data = json.loads(res.stdout)
                except json.JSONDecodeError as exc:
                    raise StorageInconsistentError(
                        f"GWS CLI returned exit code 0 but stdout is not valid JSON: {exc}"
                    )
                if not isinstance(data, dict):
                    raise StorageInconsistentError(
                        f"GWS CLI returned exit code 0 but JSON root is not an object (got {type(data).__name__})."
                    )
                if "error" in data:
                    raise StorageInconsistentError("GWS CLI returned an error object (details suppressed).")
                return data

            stderr_lower = (res.stderr or "").lower()
            stdout_lower = (res.stdout or "").lower()
            combined = f"{stderr_lower} {stdout_lower}"
            if "backend unavailable" in combined and attempt < effective_retries:
                time.sleep(0.3 * (attempt + 1))
                continue

            if res.returncode == 2:
                raise DriveAuthenticationRequiredError(
                    "GWS authentication error: credentials missing or expired in isolated config."
                )
            if res.returncode == 3:
                raise ValueError("GWS validation error: command parameters invalid.")
            if "403" in combined or "insufficient" in combined or "permission denied" in combined or "forbidden" in combined:
                raise PermissionError("GWS permission denied (HTTP 403): permission_denied.")
            if "connection refused" in combined or "network is unreachable" in combined or "temporary failure in name resolution" in combined or "timed out" in combined or "timeout" in combined:
                raise ConnectionError("GWS network error: connection_or_timeout_failure.")
            raise RuntimeError(f"GWS command failed with exit code {res.returncode} (category: api_error).")

    def check_connection(self) -> DriveConnectionStatus:
        """Verify authentication against isolated config without emitting secrets or personal email."""
        cmd = [self.bin_path, "auth", "status"]
        try:
            data = self._execute_gws_command(cmd)
        except Exception as e:
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=[],
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=f"Auth status check failed: {e}",
                account_verified=False,
            )

        # Phase 1: Storage & Decryption check
        # Real GWS CLI schema: when credentials cannot be decrypted, encryption_valid is False and
        # encryption_error is set. token_valid, email, and scopes fields are completely omitted.
        if data.get("encryption_valid") is False or "encryption_error" in data:
            enc_err = "Credentials decryption failed."
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=[],
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=f"Isolated GWS auth incomplete: {enc_err}",
                account_verified=False,
            )

        # Phase 2: Token refresh & validity check
        # When credentials are readable, GWS CLI contacts authorization server and sets token_valid: bool.
        token_valid = bool(data.get("token_valid", False))
        if not token_valid:
            tok_err = "OAuth token is invalid or expired."
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=[],
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=f"Isolated GWS auth incomplete: {tok_err} (token_valid=False)",
                account_verified=False,
            )

        # Phase 3: Exact Scope Allowlist Check
        # Enforce exact allowlist: drive.file plus observed openid/email/profile/userinfo scopes.
        # Strictly reject all other scopes (e.g. https://mail.google.com/, drive.readonly,
        # metadata.readonly, spreadsheets, calendar, cloud-platform, etc.)
        scopes = data.get("scopes", [])
        if not isinstance(scopes, list):
            scopes = []

        disallowed_scopes = [s for s in scopes if not isinstance(s, str) or s not in ALLOWED_OAUTH_SCOPES]
        if disallowed_scopes:
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=[],
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=(
                    "Isolated GWS auth rejected: broad or unauthorized scope(s) detected. "
                    "Fictional trial strictly enforces exact allowlist (drive.file and openid/email/profile/userinfo) "
                    "and forbids broad Google Drive, Gmail, Drive readonly, Cloud Platform, or third-party service scopes."
                ),
                account_verified=False,
            )

        if self.required_scope not in scopes:
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=scopes,
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=f"Isolated GWS auth incomplete: required scope '{self.required_scope}' missing from granted scopes.",
                account_verified=False,
            )

        if self.required_scope not in scopes:
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=scopes,
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message=f"Isolated GWS auth incomplete: required scope '{self.required_scope}' missing from granted scopes.",
                account_verified=False,
            )

        # Phase 4: Identity match
        # Observed GWS CLI schema returns 'user': str containing user account identity.
        # Defensively falls back to 'email' or 'account' for alternative CLI/wrapper variants.
        actual_user = data.get("user") or data.get("email") or data.get("account") or ""
        if not actual_user or not isinstance(actual_user, str) or not actual_user.strip():
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="gws_cli_isolated",
                account_identity=None,
                granted_scopes=scopes,
                required_scope=self.required_scope,
                is_mock=False,
                diagnostic_message="Account identity mismatch: authenticated user identity is absent from token metadata.",
                account_verified=False,
            )

        actual_acc_norm = actual_user.strip().lower()
        if self.intended_account:
            exp_acc_norm = str(self.intended_account).strip().lower()
            if actual_acc_norm != exp_acc_norm:
                return DriveConnectionStatus(
                    is_connected=False,
                    auth_method="gws_cli_isolated",
                    account_identity=None,
                    granted_scopes=scopes,
                    required_scope=self.required_scope,
                    is_mock=False,
                    diagnostic_message="Account identity mismatch: account identity does not match authorized showcase account.",
                    account_verified=False,
                )

        return DriveConnectionStatus(
            is_connected=True,
            auth_method="gws_cli_bounded_experimental",
            account_identity=None,  # Redacted for privacy
            granted_scopes=scopes,
            required_scope=self.required_scope,
            is_mock=False,
            diagnostic_message="Connected to authorized isolated GWS environment for dedicated folder with verified account identity",
            account_verified=True,
        )

    def _verify_file_in_dedicated_folder(self, file_id: str) -> Dict[str, Any]:
        """Verify that file_id exists, is not trashed, and has self.dedicated_folder_id in its parents."""
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "get",
            "--params",
            json.dumps({"fileId": file_id, "fields": "id,name,mimeType,parents,size,trashed"}),
        ]
        info = self._execute_gws_command(cmd)
        parents = info.get("parents", [])
        if self.dedicated_folder_id not in parents:
            raise DrivePreconditionNotSupportedError(
                f"Access denied: file '{file_id}' parent {parents} is outside dedicated folder '{self.dedicated_folder_id}'."
            )
        if info.get("trashed"):
            raise DrivePreconditionNotSupportedError(
                f"Access denied: file '{file_id}' is trashed."
            )
        return info

    def get_or_create_root_folder(self, folder_name: str = "OKF-Memory") -> DriveFileInfo:
        """Return dedicated root folder metadata."""
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "get",
            "--params",
            json.dumps({"fileId": self.dedicated_folder_id, "fields": "id,name,mimeType,modifiedTime"}),
        ]
        data = self._execute_gws_command(cmd)
        return DriveFileInfo(
            file_id=data["id"],
            name=data.get("name", folder_name),
            mime_type=data.get("mimeType", "application/vnd.google-apps.folder"),
            etag="",
            modified_time=data.get("modifiedTime") or None,
        )

    def find_root_folder(self, folder_name: str = "OKF-Memory") -> Optional[DriveFileInfo]:
        return self.get_or_create_root_folder(folder_name)

    def list_files(
        self, parent_id: Optional[str] = None, name_filter: Optional[str] = None
    ) -> List[DriveFileInfo]:
        target_parent = parent_id or self.dedicated_folder_id
        if target_parent != self.dedicated_folder_id:
            raise DrivePreconditionNotSupportedError(
                f"Access denied: parent_id '{target_parent}' is outside dedicated folder '{self.dedicated_folder_id}'."
            )
        q = f"'{self.dedicated_folder_id}' in parents and trashed = false"
        if name_filter:
            q += f" and name = '{escape_drive_query_string(name_filter)}'"

        cmd = [
            self.bin_path,
            "drive",
            "files",
            "list",
            "--params",
            json.dumps({"q": q, "fields": "files(id,name,mimeType,modifiedTime,size),nextPageToken"}),
        ]
        data = self._execute_gws_command(cmd)
        if not isinstance(data, dict):
            raise StorageInconsistentError(
                f"Drive file listing failed: expected JSON object from GWS CLI, got {type(data).__name__}."
            )
        if "error" in data:
            raise StorageInconsistentError(f"Drive file listing returned error: {data['error']}")
        if bool(data.get("nextPageToken")):
            raise StorageInconsistentError(
                "Drive file listing truncated: nextPageToken returned without pagination handling. "
                "Failing closed to prevent partial directory listings."
            )
        if "files" not in data:
            raise StorageInconsistentError(
                "Drive file listing response is missing required 'files' key."
            )
        files = data["files"]
        if not isinstance(files, list):
            raise StorageInconsistentError(
                f"Drive file listing 'files' field is not a list (got {type(files).__name__})."
            )

        result = []
        for f in files:
            result.append(
                DriveFileInfo(
                    file_id=f["id"],
                    name=f["name"],
                    mime_type=f.get("mimeType", "text/plain"),
                    etag="",
                    modified_time=f.get("modifiedTime") or None,
                    parent_id=self.dedicated_folder_id,
                    size_bytes=int(f.get("size", 0)),
                )
            )
        return result

    def get_file_content(self, file_id: str) -> str:
        # Enforce exact parent folder membership
        file_meta = self._verify_file_in_dedicated_folder(file_id)
        if int(file_meta.get("size", 0)) == 0:
            return ""

        # gws -o requires local path in current directory
        retries = 2
        for attempt in range(retries + 1):
            tmp_fd, tmp_name = tempfile.mkstemp(dir=Path(".").resolve(), prefix=".gws_dl_")
            os.close(tmp_fd)
            try:
                cmd = [
                    self.bin_path,
                    "drive",
                    "files",
                    "get",
                    "--params",
                    json.dumps({"fileId": file_id, "alt": "media"}),
                    "-o",
                    tmp_name,
                ]
                env = self._get_execution_env()
                try:
                    res = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=False,
                        env=env,
                        timeout=self.timeout_seconds,
                    )
                except subprocess.TimeoutExpired as exc:
                    if attempt < retries:
                        time.sleep(0.3 * (attempt + 1))
                        continue
                    raise TimeoutError(f"GWS CLI get_file_content timed out after {self.timeout_seconds}s.") from exc

                if res.returncode == 0:
                    p = Path(tmp_name)
                    if p.is_file() and p.stat().st_size > 0:
                        raw_bytes = p.read_bytes()
                        return raw_bytes.decode("utf-8")

                    # Fallback: if GWS output media to stdout instead of -o
                    stdout_raw = res.stdout
                    if isinstance(stdout_raw, str):
                        stdout_bytes = stdout_raw.encode("utf-8")
                    else:
                        stdout_bytes = stdout_raw or b""
                    lines = stdout_bytes.splitlines(keepends=True)
                    content_lines = [l for l in lines if not l.startswith(b"Using keyring backend:")]
                    out_bytes = b"".join(content_lines)
                    if not out_bytes and int(file_meta.get("size", 0)) > 0:
                        raise StorageInconsistentError(
                            f"Download verification failed: Drive reported {file_meta.get('size')} bytes, but received empty content."
                        )
                    return out_bytes.decode("utf-8")

                stderr_raw = res.stderr
                if isinstance(stderr_raw, bytes):
                    stderr_decoded = stderr_raw.decode("utf-8", errors="replace")
                else:
                    stderr_decoded = str(stderr_raw or "")

                stdout_raw = res.stdout
                if isinstance(stdout_raw, bytes):
                    stdout_decoded = stdout_raw.decode("utf-8", errors="replace")
                else:
                    stdout_decoded = str(stdout_raw or "")

                stderr_lower = stderr_decoded.lower()
                stdout_lower = stdout_decoded.lower()
                combined = f"{stderr_lower} {stdout_lower}"
                if "backend unavailable" in combined and attempt < retries:
                    time.sleep(0.3 * (attempt + 1))
                    continue

                if res.returncode == 2:
                    raise DriveAuthenticationRequiredError(
                        "GWS authentication error: credentials missing or expired in isolated config."
                    )
                if "403" in combined or "insufficient" in combined or "permission denied" in combined or "forbidden" in combined:
                    raise PermissionError("GWS permission denied (HTTP 403: permission_denied).")
                if "connection refused" in combined or "network is unreachable" in combined or "temporary failure in name resolution" in combined or "timed out" in combined or "timeout" in combined:
                    raise ConnectionError("GWS network error: connection_or_timeout_failure.")
                raise RuntimeError(f"GWS command failed with exit code {res.returncode} (category: api_error).")
            finally:
                Path(tmp_name).unlink(missing_ok=True)

    def create_file(
        self, name: str, content: str, parent_id: Optional[str] = None, mime_type: str = "text/markdown"
    ) -> DriveFileInfo:
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        target_parent = parent_id or self.dedicated_folder_id
        if target_parent != self.dedicated_folder_id:
            raise DrivePreconditionNotSupportedError(
                f"Access denied: create_file parent_id '{target_parent}' outside dedicated folder '{self.dedicated_folder_id}'."
            )
        tmp_fd, tmp_name = tempfile.mkstemp(dir=Path(".").resolve(), prefix=".gws_ul_")
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)

        # Store json/jsonl as text/plain media so GWS CLI downloads exact raw bytes without pretty-printing
        upload_mime = "text/plain" if mime_type in ("application/json", "application/jsonl") else mime_type

        try:
            body = {
                "name": name,
                "parents": [target_parent],
                "mimeType": upload_mime,
            }
            cmd = [
                self.bin_path,
                "drive",
                "files",
                "create",
                "--json",
                json.dumps(body),
                "--upload",
                tmp_name,
                "--upload-content-type",
                upload_mime,
            ]
            res = self._execute_gws_command(cmd, is_mutation=True)
            return DriveFileInfo(
                file_id=res["id"],
                name=name,
                mime_type=mime_type,
                etag="",
                modified_time=res.get("modifiedTime") or None,
                parent_id=target_parent,
                size_bytes=len(content.encode("utf-8")),
            )
        finally:
            Path(tmp_name).unlink(missing_ok=True)

    def update_file(
        self, file_id: str, content: str, expected_etag: Optional[str] = None
    ) -> DriveFileInfo:
        """Update file in dedicated folder using GWS CLI multipart PATCH."""
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        # Enforce exact parent folder membership
        file_meta = self._verify_file_in_dedicated_folder(file_id)

        tmp_fd, tmp_name = tempfile.mkstemp(dir=Path(".").resolve(), prefix=".gws_ul_")
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)

        file_name = file_meta.get("name", "")
        upload_mime = "text/markdown" if file_name.endswith(".md") else "text/plain"

        try:
            cmd = [
                self.bin_path,
                "drive",
                "files",
                "update",
                "--params",
                json.dumps({"fileId": file_id}),
                "--upload",
                tmp_name,
                "--upload-content-type",
                upload_mime,
            ]
            res = self._execute_gws_command(cmd, is_mutation=True)
            return DriveFileInfo(
                file_id=file_id,
                name=res.get("name", file_name),
                mime_type=res.get("mimeType", upload_mime),
                etag="",
                modified_time=res.get("modifiedTime") or None,
                parent_id=self.dedicated_folder_id,
                size_bytes=len(content.encode("utf-8")),
            )
        finally:
            Path(tmp_name).unlink(missing_ok=True)

    def delete_file(self, file_id: str) -> bool:
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        # Enforce exact parent folder membership
        self._verify_file_in_dedicated_folder(file_id)
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "delete",
            "--params",
            json.dumps({"fileId": file_id}),
        ]
        self._execute_gws_command(cmd, is_mutation=True)
        return True

    def create_subfolder(self, folder_name: str) -> "BoundedGWSDriveAdapter":
        """Create a dedicated subfolder inside dedicated_folder_id and return a new adapter bound to it."""
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        body = {
            "name": folder_name,
            "parents": [self.dedicated_folder_id],
            "mimeType": "application/vnd.google-apps.folder",
        }
        cmd = [
            self.bin_path,
            "drive",
            "files",
            "create",
            "--json",
            json.dumps(body),
        ]
        res = self._execute_gws_command(cmd, is_mutation=True)
        subfolder_id = res["id"]
        return BoundedGWSDriveAdapter(
            dedicated_folder_id=subfolder_id,
            config_dir=str(self.config_dir),
            keyring_backend=self.keyring_backend,
            bin_path=self.bin_path,
            intended_account=self.intended_account,
            dry_run=self.dry_run,
        )

    def acquire_lease(self, lease_name: str, holder: str, ttl_seconds: int = 60) -> Dict[str, Any]:
        raise DrivePreconditionNotSupportedError(
            "Drive cooperative leases are not supported over GWS CLI; mutual exclusion is enforced by SingleMacDriveAuthority flock."
        )

    def release_lease(self, lease_name: str, lease_token: str) -> bool:
        raise DrivePreconditionNotSupportedError("Drive cooperative lease release not supported.")


class MockDriveAdapter(BaseDriveAdapter):
    """In-memory mock Google Drive adapter for local verification and reproducible trials.
    
    Explicitly labeled as mock (`is_mock = True`). Simulates:
    - Dedicated root folder structure
    - Unique Drive file IDs and versioned ETags
    - ETag precondition checks (HTTP 412 emulation)
    - Drive lease files with TTL and conflict detection
    - Simulated network errors and partial write interruptions
    """
    def __init__(
        self,
        account_identity: str = "fictional-user@example.test",
        dedicated_folder_id: Optional[str] = None,
        dry_run: bool = False,
        authorized_account: Optional[str] = None,
    ):
        self.account_identity = account_identity
        self.dedicated_folder_id = dedicated_folder_id
        self.dry_run = dry_run
        self.authorized_account = authorized_account
        self.is_connected = True
        self.files: Dict[str, Dict[str, Any]] = {}
        self.folders: Dict[str, Dict[str, Any]] = {}
        self.leases: Dict[str, Dict[str, Any]] = {}
        self.id_counter = 1
        self.etag_counter = 1

        # Failure injection hooks for testing
        self.simulate_network_failure: bool = False
        self.fail_after_n_writes: Optional[int] = None
        self._writes_performed: int = 0

    def _verify_dedicated_folder(self, file_id: str) -> None:
        if self.dedicated_folder_id is not None:
            if file_id not in self.files:
                raise FileNotFoundError(f"Mock Drive file {file_id} not found")
            p = self.files[file_id].get("parent_id")
            if p != self.dedicated_folder_id:
                raise DrivePreconditionNotSupportedError(
                    f"Access denied: file '{file_id}' parent '{p}' outside dedicated folder '{self.dedicated_folder_id}'."
                )

    def check_connection(self) -> DriveConnectionStatus:
        if not self.is_connected:
            return DriveConnectionStatus(
                is_connected=False,
                auth_method="mock",
                account_identity=None,
                granted_scopes=[],
                is_mock=True,
                diagnostic_message="Mock Drive adapter is disconnected",
            )
        return DriveConnectionStatus(
            is_connected=True,
            auth_method="mock",
            account_identity=self.account_identity,
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            is_mock=True,
            diagnostic_message="Connected to local in-memory Mock Drive environment",
            account_verified=True,
        )

    def _check_write_failure(self) -> None:
        if self.simulate_network_failure:
            raise ConnectionError("Simulated Google Drive network drop during upload")
        if self.fail_after_n_writes is not None:
            if self._writes_performed >= self.fail_after_n_writes:
                raise ConnectionError(
                    f"Simulated mid-transaction failure after {self._writes_performed} file writes"
                )
            self._writes_performed += 1

    def find_root_folder(self, folder_name: str = "OKF-Memory") -> Optional[DriveFileInfo]:
        if self.dedicated_folder_id is not None and self.dedicated_folder_id in self.folders:
            f = self.folders[self.dedicated_folder_id]
            return DriveFileInfo(
                file_id=self.dedicated_folder_id,
                name=f["name"],
                mime_type="application/vnd.google-apps.folder",
                etag=f["etag"],
                modified_time=f["modified_time"],
            )
        for fid, f in self.folders.items():
            if f["name"] == folder_name:
                return DriveFileInfo(
                    file_id=fid,
                    name=folder_name,
                    mime_type="application/vnd.google-apps.folder",
                    etag=f["etag"],
                    modified_time=f["modified_time"],
                )
        return None

    def get_or_create_root_folder(self, folder_name: str = "OKF-Memory") -> DriveFileInfo:
        existing = self.find_root_folder(folder_name)
        if existing:
            return existing
        fid = f"mock-folder-{self.id_counter}"
        self.id_counter += 1
        now = datetime.now(timezone.utc).isoformat()
        etag = f"etag-folder-{self.etag_counter}"
        self.etag_counter += 1
        self.folders[fid] = {
            "name": folder_name,
            "etag": etag,
            "modified_time": now,
        }
        return DriveFileInfo(
            file_id=fid,
            name=folder_name,
            mime_type="application/vnd.google-apps.folder",
            etag=etag,
            modified_time=now,
        )

    def list_files(self, parent_id: Optional[str] = None, name_filter: Optional[str] = None) -> List[DriveFileInfo]:
        result = []
        target_parent = parent_id if parent_id is not None else self.dedicated_folder_id
        for fid, f in self.files.items():
            if target_parent is not None and f.get("parent_id") != target_parent:
                continue
            if name_filter is not None and f.get("name") != name_filter:
                continue
            result.append(
                DriveFileInfo(
                    file_id=fid,
                    name=f["name"],
                    mime_type=f["mime_type"],
                    etag=f["etag"],
                    modified_time=f["modified_time"],
                    parent_id=f.get("parent_id"),
                    size_bytes=len(f["content"].encode("utf-8")),
                )
            )
        return result

    def get_file_content(self, file_id: str) -> str:
        self._verify_dedicated_folder(file_id)
        if file_id not in self.files:
            raise FileNotFoundError(f"Mock Drive file {file_id} not found")
        return self.files[file_id]["content"]

    def create_file(
        self, name: str, content: str, parent_id: Optional[str] = None, mime_type: str = "text/markdown"
    ) -> DriveFileInfo:
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        self._check_write_failure()
        target_parent = parent_id or self.dedicated_folder_id
        if self.dedicated_folder_id is not None and target_parent != self.dedicated_folder_id:
            raise DrivePreconditionNotSupportedError(
                f"Access denied: create_file parent_id '{target_parent}' outside dedicated folder '{self.dedicated_folder_id}'."
            )
        fid = f"mock-file-{self.id_counter}"
        self.id_counter += 1
        now = datetime.now(timezone.utc).isoformat()
        etag = f"etag-v{self.etag_counter}"
        self.etag_counter += 1

        self.files[fid] = {
            "name": name,
            "content": content,
            "mime_type": mime_type,
            "parent_id": target_parent,
            "etag": etag,
            "modified_time": now,
        }
        return DriveFileInfo(
            file_id=fid,
            name=name,
            mime_type=mime_type,
            etag=etag,
            modified_time=now,
            parent_id=target_parent,
            size_bytes=len(content.encode("utf-8")),
        )

    def update_file(
        self, file_id: str, content: str, expected_etag: Optional[str] = None
    ) -> DriveFileInfo:
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        self._check_write_failure()
        self._verify_dedicated_folder(file_id)
        if file_id not in self.files:
            raise FileNotFoundError(f"Mock Drive file {file_id} not found")

        current = self.files[file_id]
        if expected_etag is not None and current["etag"] != expected_etag:
            raise DrivePreconditionFailedError(
                f"HTTP 412 Precondition Failed: Expected ETag '{expected_etag}', but current file ETag is '{current['etag']}'"
            )

        now = datetime.now(timezone.utc).isoformat()
        new_etag = f"etag-v{self.etag_counter}"
        self.etag_counter += 1

        current["content"] = content
        current["etag"] = new_etag
        current["modified_time"] = now

        return DriveFileInfo(
            file_id=file_id,
            name=current["name"],
            mime_type=current["mime_type"],
            etag=new_etag,
            modified_time=now,
            parent_id=current.get("parent_id"),
            size_bytes=len(content.encode("utf-8")),
        )

    def delete_file(self, file_id: str) -> bool:
        if self.dry_run:
            raise DrivePreconditionNotSupportedError("Operation rejected: dry_run mode is active.")
        self._check_write_failure()
        self._verify_dedicated_folder(file_id)
        if file_id in self.files:
            del self.files[file_id]
            return True
        return False

    def acquire_lease(self, lease_name: str, holder: str, ttl_seconds: int = 60) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        if lease_name in self.leases:
            existing = self.leases[lease_name]
            expires_at = datetime.fromisoformat(existing["expires_at"])
            if now < expires_at:
                raise DriveLeaseConflictError(
                    f"Drive lease '{lease_name}' is currently held by '{existing['holder']}' until {existing['expires_at']}"
                )

        token = f"lease-token-{uuid.uuid4().hex[:8]}"
        expires_at = now + timedelta(seconds=ttl_seconds)
        lease_data = {
            "lease_name": lease_name,
            "holder": holder,
            "token": token,
            "acquired_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        self.leases[lease_name] = lease_data
        return lease_data

    def release_lease(self, lease_name: str, lease_token: str) -> bool:
        if lease_name in self.leases:
            if self.leases[lease_name]["token"] == lease_token:
                del self.leases[lease_name]
                return True
        return False

    def create_subfolder(self, folder_name: str) -> "MockDriveAdapter":
        """Create a dedicated subfolder and return a child mock adapter bound to it."""
        fid = f"mock-folder-{self.id_counter}"
        self.id_counter += 1
        now = datetime.now(timezone.utc).isoformat()
        etag = f"etag-folder-{self.etag_counter}"
        self.etag_counter += 1
        self.folders[fid] = {
            "name": folder_name,
            "etag": etag,
            "modified_time": now,
            "parent_id": self.dedicated_folder_id,
        }
        child = MockDriveAdapter(
            account_identity=self.account_identity,
            dedicated_folder_id=fid,
            dry_run=self.dry_run,
            authorized_account=getattr(self, "authorized_account", None),
        )
        child.files = self.files
        child.folders = self.folders
        child.leases = self.leases
        child.id_counter = self.id_counter
        child.etag_counter = self.etag_counter
        child.simulate_network_failure = self.simulate_network_failure
        child.fail_after_n_writes = self.fail_after_n_writes
        return child


class DriveSyncWorkflow:
    """Manages Drive upload/download workflow with verifiable approval and safety boundaries."""
    def __init__(self, adapter: BaseDriveAdapter, allow_unconditional_overwrite: bool = False):
        self.adapter = adapter
        self.allow_unconditional_overwrite = allow_unconditional_overwrite

    def export_approved_proposal(
        self,
        proposal: Proposal,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Export an approved proposal to Drive with verifiable checks and lease locks."""
        # 1. Enforce user approval and tamper-evident digest check
        if not proposal.is_approved:
            raise UnapprovedWriteError(
                f"Drive export rejected: Proposal {proposal.proposal_id} has not been approved by user."
            )
        if not proposal.is_verified_approval():
            raise UnapprovedWriteError(
                f"Drive export rejected: Proposal {proposal.proposal_id} digest mismatch. Content was modified after approval."
            )

        # 2. Check connection and scope
        conn = self.adapter.check_connection()
        if not conn.is_connected:
            raise DriveAuthenticationRequiredError(
                f"Drive export blocked: {conn.diagnostic_message}"
            )

        # 3. Ensure root folder
        root_folder = self.adapter.get_or_create_root_folder("OKF-Memory")

        # 4. Acquire cooperative Drive lease
        lease_name = ".drive-sync.lease"
        lease = self.adapter.acquire_lease(lease_name=lease_name, holder=actor, ttl_seconds=45)

        uploaded_files = []
        try:
            card = proposal.proposed_card
            card_filename = f"{card.id}.md"
            rendered_card = card.render_markdown()

            # Check if card already exists on Drive
            existing_cards = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=card_filename)
            if existing_cards:
                # If adapter is GWSDriveAdapter, check if unconditional overwrite is explicitly permitted
                if isinstance(self.adapter, GWSDriveAdapter):
                    if not self.allow_unconditional_overwrite:
                        raise DrivePreconditionNotSupportedError(
                            "Drive update refused: GWS CLI does not support ETag conditional writes, "
                            "and allow_unconditional_overwrite is False."
                        )
                    expected_etag = None
                else:
                    expected_etag = existing_cards[0].etag

                updated_info = self.adapter.update_file(
                    file_id=existing_cards[0].file_id,
                    content=rendered_card,
                    expected_etag=expected_etag,
                )
                uploaded_files.append(updated_info)
            else:
                created_info = self.adapter.create_file(
                    name=card_filename,
                    content=rendered_card,
                    parent_id=root_folder.file_id,
                )
                uploaded_files.append(created_info)

            # Record history event
            history_filename = f"{card.id}-events.jsonl"
            history_line = json.dumps({
                "card_id": card.id,
                "actor": actor,
                "action": proposal.action_type,
                "digest": proposal.approved_digest,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }) + "\n"
            existing_hist = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=history_filename)
            if existing_hist:
                cur_content = self.adapter.get_file_content(existing_hist[0].file_id)
                new_content = cur_content + history_line
                h_etag = None if isinstance(self.adapter, GWSDriveAdapter) else existing_hist[0].etag
                h_info = self.adapter.update_file(existing_hist[0].file_id, new_content, expected_etag=h_etag)
                uploaded_files.append(h_info)
            else:
                h_info = self.adapter.create_file(history_filename, history_line, parent_id=root_folder.file_id)
                uploaded_files.append(h_info)

            return {
                "success": True,
                "is_mock": conn.is_mock,
                "proposal_id": proposal.proposal_id,
                "approved_digest": proposal.approved_digest,
                "files_written": [f.to_dict() for f in uploaded_files],
                "lease_token": lease["token"],
            }
        finally:
            self.adapter.release_lease(lease_name=lease_name, lease_token=lease["token"])


class ManifestDriveSyncWorkflow:
    """Offline mock experiment for manifest-pointer and content-addressed storage patterns.
    
    DISCLOSURE OF EXACT ARCHITECTURAL LIMITATIONS:
    1. Offline Mock Experiment Only: This workflow is an offline simulation designed to test
       hash deduplication and manifest-guided lookups in MockDriveAdapter. It is NOT implementation-ready
       for cloud Drive and does NOT provide proven cloud safety.
    2. Unconditional Root Updates: In Google Drive, updating 'root-manifest.json' is an unconditional
       write. The live GWSDriveAdapter explicitly refuses in-place updates (DrivePreconditionNotSupportedError)
       because GWS CLI does not support conditional HTTP updates (If-Match / CAS). Updating the root
       manifest on Drive is neither atomic nor concurrency-safe.
    3. Non-Mock Adapter Guard: This class enforces a strict guard refusing to instantiate or execute
       with any non-mock adapter.
    4. Offline Mock Only: Concurrency conflict detection and crash recovery are demonstrated only
       within the in-memory MockDriveAdapter environment, not on Google Drive infrastructure.
    """
    def __init__(self, adapter: BaseDriveAdapter, folder_name: str = "OKF-Memory"):
        # Strict guard: Prevent execution on any non-mock adapter
        if not getattr(adapter, "is_mock", False):
            conn = adapter.check_connection()
            if not conn.is_mock:
                raise DrivePreconditionNotSupportedError(
                    "ManifestDriveSyncWorkflow is an offline mock experiment and cannot run on a non-mock adapter. "
                    "The live Drive adapter explicitly refuses unconditional root updates because GWS CLI does not "
                    "support atomic conditional writes (If-Match / CAS). Safe cloud root pointer updates remain unverified."
                )
        self.adapter = adapter
        self.folder_name = folder_name

    def get_root_manifest(self, root_folder_id: str) -> Optional[Dict[str, Any]]:
        root_files = self.adapter.list_files(parent_id=root_folder_id, name_filter="root-manifest.json")
        if not root_files:
            return None
        # Handle duplicate root-manifest files via deduplication
        target_file = self.resolve_duplicate_drive_files(parent_id=root_folder_id, name_filter="root-manifest.json")
        raw = self.adapter.get_file_content(target_file.file_id)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise StorageInconsistentError("root-manifest.json contains corrupted JSON data")

    def resolve_duplicate_drive_files(self, parent_id: str, name_filter: str) -> DriveFileInfo:
        """Resolve Drive files sharing the same name using content hash deduplication."""
        files = self.adapter.list_files(parent_id=parent_id, name_filter=name_filter)
        if not files:
            raise FileNotFoundError(f"No Drive file found named '{name_filter}' in folder {parent_id}")
        if len(files) == 1:
            return files[0]

        # Multi-file collision in Drive: compute hashes to determine if idempotent duplicate
        hashes = {}
        for f in files:
            content = self.adapter.get_file_content(f.file_id)
            h = hashlib.sha256(content.encode("utf-8")).hexdigest()
            hashes[f.file_id] = h

        unique_hashes = set(hashes.values())
        if len(unique_hashes) == 1:
            # Idempotent duplicate: identical content created by retry or concurrent identical write
            return files[0]

        raise StorageInconsistentError(
            f"Branching conflict detected: found {len(files)} Drive files named '{name_filter}' "
            f"with {len(unique_hashes)} divergent content hashes ({list(unique_hashes)}). "
            f"Failing closed to prevent silent data corruption."
        )

    def commit_proposal(
        self,
        proposal: Proposal,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Commit an approved proposal using the offline mock manifest protocol."""
        # 1. Enforce user approval and tamper-evident digest
        if not proposal.is_approved:
            raise UnapprovedWriteError(
                f"Drive export rejected: Proposal {proposal.proposal_id} has not been approved."
            )
        if not proposal.is_verified_approval():
            raise UnapprovedWriteError(
                f"Drive export rejected: Proposal {proposal.proposal_id} digest mismatch. Content modified after approval."
            )

        # 2. Check connection
        conn = self.adapter.check_connection()
        if not conn.is_connected:
            raise DriveAuthenticationRequiredError(
                f"Drive export blocked: {conn.diagnostic_message}"
            )

        # 3. Ensure root folder
        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)

        # 4. Read active manifest
        current_root = self.get_root_manifest(root_folder.file_id)
        if current_root is None:
            current_cards: Dict[str, Any] = {}
            current_tx_seq = 0
        else:
            current_cards = dict(current_root.get("cards", {}))
            current_tx_seq = int(current_root.get("tx_seq", 0))

        # 5. Render card and compute content hash
        card = proposal.proposed_card
        rendered = card.render_markdown()
        content_hash = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:12]
        rev_filename = f"{card.id}.r{card.revision}.{content_hash}.md"

        # 6. Branching conflict and predecessor revision validation
        if card.supersedes:
            pred_id = card.supersedes
            if pred_id not in current_cards:
                raise StorageInconsistentError(
                    f"Predecessor validation failed: predecessor card '{pred_id}' not found in active manifest."
                )
            pred_entry = current_cards[pred_id]
            # Check if predecessor is already superseded (prevents divergent concurrent successors)
            if pred_entry.get("status") == "superseded":
                raise StorageInconsistentError(
                    f"Concurrency conflict: Predecessor card '{pred_id}' is already superseded "
                    f"(superseded_by: '{pred_entry.get('superseded_by')}'). "
                    f"Concurrent divergent successor '{card.id}' rejected."
                )
            # Check expected revision if specified in proposal
            if proposal.expected_revision is not None and pred_entry.get("revision") != proposal.expected_revision:
                raise StorageInconsistentError(
                    f"Revision conflict on predecessor '{pred_id}': expected revision {proposal.expected_revision}, "
                    f"but predecessor is at revision {pred_entry.get('revision')}."
                )

        if card.id in current_cards:
            prev_entry = current_cards[card.id]
            if prev_entry.get("revision", 0) >= card.revision and prev_entry.get("content_hash") != content_hash:
                raise StorageInconsistentError(
                    f"Branching conflict detected for card {card.id}: current revision {prev_entry.get('revision')} "
                    f"is already committed with hash {prev_entry.get('content_hash')}. Cannot commit revision {card.revision}."
                )

        tx_id = f"tx-{uuid.uuid4().hex[:8]}"

        # 7. Upload staged files (Quarantined until manifest commit)
        staged_card_name = f".staged-{tx_id}-{rev_filename}"
        card_file = self.adapter.create_file(
            name=staged_card_name,
            content=rendered,
            parent_id=root_folder.file_id,
            mime_type="text/markdown",
        )

        history_line = json.dumps({
            "card_id": card.id,
            "actor": actor,
            "action": proposal.action_type,
            "digest": proposal.approved_digest,
            "revision": card.revision,
            "content_hash": content_hash,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }) + "\n"
        staged_hist_name = f".staged-{tx_id}-{card.id}-event.jsonl"
        hist_file = self.adapter.create_file(
            name=staged_hist_name,
            content=history_line,
            parent_id=root_folder.file_id,
            mime_type="application/jsonl",
        )

        # 8. Create immutable transaction manifest
        new_tx_seq = current_tx_seq + 1
        updated_cards = dict(current_cards)
        updated_cards[card.id] = {
            "file_id": card_file.file_id,
            "filename": rev_filename,
            "revision": card.revision,
            "content_hash": content_hash,
            "status": card.status.value,
            "supersedes": card.supersedes,
            "title": card.title,
            "updated_at": card.updated_at,
        }

        # If card supersedes predecessor, update predecessor status in manifest
        if card.supersedes and card.supersedes in updated_cards:
            pred_entry = dict(updated_cards[card.supersedes])
            pred_entry["status"] = "superseded"
            pred_entry["superseded_by"] = card.id
            updated_cards[card.supersedes] = pred_entry

        manifest_data = {
            "schema_version": "OKF-CAMPS-v0.1",
            "tx_seq": new_tx_seq,
            "tx_id": tx_id,
            "committed_at": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "card_id": card.id,
            "cards": updated_cards,
        }
        manifest_json = json.dumps(manifest_data, indent=2)
        manifest_hash = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()[:12]
        manifest_filename = f"manifest-seq{new_tx_seq:04d}-{manifest_hash}.json"
        manifest_file = self.adapter.create_file(
            name=manifest_filename,
            content=manifest_json,
            parent_id=root_folder.file_id,
            mime_type="application/json",
        )

        # 9. Commit root pointer with transaction history
        prior_tx_ids = list(current_root.get("history_tx_ids", [])) if current_root else []
        if current_root and current_root.get("tx_id"):
            prior_tx_ids.append(current_root["tx_id"])
        if tx_id not in prior_tx_ids:
            prior_tx_ids.append(tx_id)

        root_data = {
            "active_manifest_id": manifest_file.file_id,
            "active_manifest_filename": manifest_filename,
            "tx_seq": new_tx_seq,
            "tx_id": tx_id,
            "history_tx_ids": prior_tx_ids,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "cards": updated_cards,
        }
        root_json = json.dumps(root_data, indent=2)

        existing_root_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter="root-manifest.json")
        if existing_root_files:
            # Update root manifest pointer (unconditional update in mock environment)
            self.adapter.update_file(existing_root_files[0].file_id, root_json)
        else:
            self.adapter.create_file("root-manifest.json", root_json, parent_id=root_folder.file_id, mime_type="application/json")

        return {
            "success": True,
            "is_mock": conn.is_mock,
            "tx_seq": new_tx_seq,
            "tx_id": tx_id,
            "card_id": card.id,
            "revision": card.revision,
            "content_hash": content_hash,
            "manifest_file_id": manifest_file.file_id,
            "staged_files": [card_file.file_id, hist_file.file_id],
        }

    def read_card(self, card_id: str) -> Tuple[MemoryCard, Dict[str, Any]]:
        """Read card using manifest-directed lookup, active_manifest_id validation, and content hash check."""
        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
        root = self.get_root_manifest(root_folder.file_id)
        if not root:
            raise FileNotFoundError("Storage not initialized: root-manifest.json not found")

        active_manifest_id = root.get("active_manifest_id")
        if not active_manifest_id:
            raise StorageInconsistentError("root-manifest.json is missing 'active_manifest_id' pointer")

        # Fetch and validate authoritative manifest file directly from adapter
        manifest_raw = self.adapter.get_file_content(active_manifest_id)
        try:
            manifest_data = json.loads(manifest_raw)
        except json.JSONDecodeError:
            raise StorageInconsistentError(f"Authoritative manifest {active_manifest_id} contains corrupted JSON data")

        # Cross-validate root pointer matches manifest metadata
        if manifest_data.get("tx_id") != root.get("tx_id") or manifest_data.get("tx_seq") != root.get("tx_seq"):
            raise StorageInconsistentError(
                f"Integrity mismatch: root pointer tx_id='{root.get('tx_id')}' / tx_seq={root.get('tx_seq')} "
                f"does not match manifest tx_id='{manifest_data.get('tx_id')}' / tx_seq={manifest_data.get('tx_seq')}"
            )

        cards = manifest_data.get("cards", {})
        if card_id not in cards:
            raise FileNotFoundError(f"Card '{card_id}' not found in active manifest {active_manifest_id}")

        entry = cards[card_id]
        content = self.adapter.get_file_content(entry["file_id"])

        # Tamper & corruption verification: verify content hash against manifest record
        actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
        if actual_hash != entry.get("content_hash"):
            raise StorageInconsistentError(
                f"Tamper or corruption detected: card '{card_id}' content hash '{actual_hash}' "
                f"does not match manifest hash '{entry.get('content_hash')}'"
            )

        card = MemoryCard.parse_markdown(content)
        return card, entry

    def scan_uncommitted_staging_files(self) -> List[DriveFileInfo]:
        """Find in-flight staging files from interrupted or aborted transactions.
        
        A staging file has prefix '.staged-<tx_id>-...'. If its tx_id is not recorded
        in the committed root manifest, it is an uncommitted orphan.
        """
        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
        all_files = self.adapter.list_files(parent_id=root_folder.file_id)
        root = self.get_root_manifest(root_folder.file_id)
        committed_tx_ids = set()
        if root:
            if root.get("tx_id"):
                committed_tx_ids.add(root["tx_id"])
            for t in root.get("history_tx_ids", []):
                committed_tx_ids.add(t)

        uncommitted = []
        for f in all_files:
            if f.name.startswith(".staged-"):
                parts = f.name.split("-")
                # e.g. ['.staged', 'tx', '12345678', ...]
                if len(parts) >= 3 and parts[1] == "tx":
                    file_tx = f"{parts[1]}-{parts[2]}"
                    if file_tx not in committed_tx_ids:
                        uncommitted.append(f)
                else:
                    uncommitted.append(f)
        return uncommitted


class SingleWriterDriveRecoveryWorkflow:
    """Offline mock simulation for designated single-writer staging and crash recovery.
    
    EXACT ARCHITECTURAL DISCLOSURES & LIMITATIONS:
    1. Experimental Simulation Only (Disabled for Live Production Use):
       This workflow is an offline experimental simulation designed to evaluate two-phase staging,
       pre-promotion hash validation, and recovery inspection in MockDriveAdapter. It is NOT proven
       cloud-safe, and CANNOT run on any live or non-mock adapter. A strict guard prohibits non-mock use.
    2. Lack of Distributed Mutual Exclusion:
       Neither Google Drive API nor GWS CLI 0.22.5 enforces mutual exclusion across concurrent writers.
       Drive permits duplicate filenames within folders, and GWS CLI lacks conditional HTTP headers
       (If-Match / If-None-Match). A caller-provided flag (such as is_designated_writer) does NOT
       coordinate independent processes or machines; two independent writer instances will both assert
       True and collide, resulting in race conditions or overwrites. True cloud single-writer operation
       remains unproven without an external consensus coordinator or native CAS API support.
    3. Multi-File Promotion Non-Atomicity & Partial Promotion Hazard:
       Promoting canonical files (successor card, predecessor card, event logs, commit receipt)
       requires multiple sequential Drive API calls. A crash or interruption midway through promotion
       leaves the storage in an inconsistent, split state.
    4. Fail-Closed Recovery on Partial Promotion:
       If a transaction is interrupted or aborted AFTER canonical promotion begins, the storage is
       flagged as corrupted (partial_promotion_detected = True, clean_state = False) and fails
       closed. An abort marker CANNOT whitewash partially promoted canonical state.
    5. Strict Pre-Promotion Validation:
       Before modifying ANY canonical file, ALL declared staged payload files must exist in storage
       and match their expected SHA-256 digests. Missing or tampered staged files fail closed before
       touching any canonical files.
    """
    def __init__(
        self,
        adapter: BaseDriveAdapter,
        folder_name: str = "OKF-Memory",
        is_designated_writer: bool = True,
    ):
        # Strict guard: Prevent execution on any non-mock adapter
        if not getattr(adapter, "is_mock", False):
            conn = adapter.check_connection()
            if not conn.is_mock:
                raise DrivePreconditionNotSupportedError(
                    "SingleWriterDriveRecoveryWorkflow is an offline experimental simulation and is disabled "
                    "for live production use. Caller assertions (such as is_designated_writer) cannot coordinate "
                    "independent writer processes, and GWS CLI 0.22.5 lacks conditional HTTP updates (If-Match / CAS) "
                    "and unique folder filename constraints needed for cloud mutual exclusion."
                )
        self.adapter = adapter
        self.folder_name = folder_name
        self.is_designated_writer = is_designated_writer

    def check_recovery_status(self, folder_id: Optional[str] = None) -> Dict[str, Any]:
        """Inspect storage folder for uncommitted, interrupted, or partially promoted transactions."""
        if not folder_id:
            root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
            folder_id = root_folder.file_id

        all_files = self.adapter.list_files(parent_id=folder_id)
        staged_txs: Dict[str, DriveFileInfo] = {}
        committed_txs: Dict[str, DriveFileInfo] = {}
        aborted_txs: Dict[str, DriveFileInfo] = {}
        journal_txs: Dict[str, DriveFileInfo] = {}

        for f in all_files:
            if f.name.startswith("staged-tx-") and f.name.endswith(".json"):
                tx_id = f.name[len("staged-tx-"):-len(".json")]
                staged_txs[tx_id] = f
            elif f.name.startswith("committed-tx-") and f.name.endswith(".json"):
                tx_id = f.name[len("committed-tx-"):-len(".json")]
                committed_txs[tx_id] = f
            elif f.name.startswith("aborted-tx-") and f.name.endswith(".json"):
                tx_id = f.name[len("aborted-tx-"):-len(".json")]
                aborted_txs[tx_id] = f
            elif f.name.startswith("journal-tx-") and f.name.endswith(".json"):
                tx_id = f.name[len("journal-tx-"):-len(".json")]
                journal_txs[tx_id] = f

        # Detect partial promotion across all uncommitted and aborted transactions
        partial_promotion_tx_ids = []

        # 1. Inspect journals: any journal recording promoted canonical files without a committed receipt
        for tx_id, j_file in journal_txs.items():
            if tx_id not in committed_txs:
                try:
                    j_raw = self.adapter.get_file_content(j_file.file_id)
                    j_data = json.loads(j_raw)
                    if j_data.get("promoted_canonical_files"):
                        partial_promotion_tx_ids.append(tx_id)
                except Exception:
                    partial_promotion_tx_ids.append(tx_id)

        # 2. Inspect aborted markers: check if an abort has partial_promotion_unresolved = True
        for tx_id, a_file in aborted_txs.items():
            try:
                a_raw = self.adapter.get_file_content(a_file.file_id)
                a_data = json.loads(a_raw)
                if a_data.get("partial_promotion_unresolved"):
                    if tx_id not in partial_promotion_tx_ids:
                        partial_promotion_tx_ids.append(tx_id)
            except Exception:
                pass

        # 3. Inspect staged transactions without committed receipts for any canonical remnants
        uncommitted = [
            tx_id for tx_id in staged_txs
            if tx_id not in committed_txs and tx_id not in aborted_txs
        ]

        for tx_id in uncommitted:
            s_file = staged_txs[tx_id]
            try:
                s_raw = self.adapter.get_file_content(s_file.file_id)
                s_data = json.loads(s_raw)
                card_id = s_data.get("card_id")
                if card_id:
                    # Check if canonical card exists
                    c_files = self.adapter.list_files(parent_id=folder_id, name_filter=f"{card_id}.md")
                    if c_files:
                        if tx_id not in partial_promotion_tx_ids:
                            partial_promotion_tx_ids.append(tx_id)
            except Exception:
                pass

        has_partial_promotion = len(partial_promotion_tx_ids) > 0
        is_interrupted = len(uncommitted) > 0 or has_partial_promotion
        clean_state = not is_interrupted and not has_partial_promotion

        diag_msg = "Storage is in clean committed state."
        if has_partial_promotion:
            diag_msg = (
                f"CRITICAL: Incomplete partial promotion detected in transaction(s) {partial_promotion_tx_ids}. "
                "Canonical files were modified before transaction completed or aborted. Storage is corrupted."
            )
        elif is_interrupted:
            diag_msg = (
                f"Storage has {len(uncommitted)} uncommitted transaction(s): {uncommitted}. "
                "Recovery inspection required before new writes."
            )

        return {
            "folder_id": folder_id,
            "total_files": len(all_files),
            "staged_tx_count": len(staged_txs),
            "committed_tx_count": len(committed_txs),
            "aborted_tx_count": len(aborted_txs),
            "uncommitted_tx_ids": uncommitted,
            "partial_promotion_detected": has_partial_promotion,
            "partial_promotion_tx_ids": partial_promotion_tx_ids,
            "is_interrupted": is_interrupted,
            "clean_state": clean_state,
            "diagnostic_message": diag_msg,
        }

    def stage_transaction(
        self,
        proposal: Proposal,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Stage a proposed write transaction with crash-safe transaction intent."""
        if not self.is_designated_writer:
            raise PermissionError(
                "Multi-writer concurrency rejected: this client is not the designated single writer. "
                "Concurrent writes over GWS CLI 0.22.5 cannot guarantee mutual exclusion."
            )

        if not proposal.is_approved or not proposal.is_verified_approval():
            raise UnapprovedWriteError(
                f"Drive export rejected: Proposal {proposal.proposal_id} lacks verified approval."
            )

        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
        status = self.check_recovery_status(root_folder.file_id)
        if status["partial_promotion_detected"]:
            raise StorageInconsistentError(
                f"Cannot stage transaction: storage contains incomplete partial promotion from transaction(s) "
                f"{status['partial_promotion_tx_ids']}. Manual inspection/repair required."
            )
        if status["is_interrupted"]:
            raise StorageInconsistentError(
                f"Cannot stage new transaction: storage contains uncommitted interrupted transaction(s) "
                f"{status['uncommitted_tx_ids']}. Clean up or recover interrupted transaction first."
            )

        card = proposal.proposed_card
        tx_id = f"tx-{uuid.uuid4().hex[:8]}"
        staged_files_info = []

        # If supersede, validate predecessor
        pred_card = None
        if card.supersedes:
            pred_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card.supersedes}.md")
            if not pred_files:
                raise StorageInconsistentError(
                    f"Predecessor card '{card.supersedes}' not found in Drive folder."
                )
            pred_raw = self.adapter.get_file_content(pred_files[0].file_id)
            try:
                pred_card = MemoryCard.parse_markdown(pred_raw)
            except Exception as e:
                raise StorageInconsistentError(
                    f"Predecessor card '{card.supersedes}' exists but cannot be parsed: {e}"
                )
            if proposal.expected_revision is not None and pred_card.revision != proposal.expected_revision:
                raise StorageInconsistentError(
                    f"Revision conflict on predecessor '{card.supersedes}': expected {proposal.expected_revision}, "
                    f"found {pred_card.revision}."
                )
            if pred_card.status == CardStatus.SUPERSEDED:
                raise StorageInconsistentError(
                    f"Concurrency conflict: Predecessor '{card.supersedes}' is already superseded "
                    f"(superseded_by: {pred_card.superseded_by})."
                )

        # 1. Render payload files
        # Successor / New card payload
        rendered_card = card.render_markdown()
        card_hash = hashlib.sha256(rendered_card.encode("utf-8")).hexdigest()
        staged_card_name = f"staged-{tx_id}-{card.id}.md"

        # Staged files manifest
        expected_files = {
            staged_card_name: card_hash,
        }

        # Event line
        event_line = json.dumps({
            "card_id": card.id,
            "actor": actor,
            "action": proposal.action_type,
            "digest": proposal.approved_digest,
            "revision": card.revision,
            "sha256": card_hash,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }) + "\n"
        event_hash = hashlib.sha256(event_line.encode("utf-8")).hexdigest()
        staged_event_name = f"staged-{tx_id}-{card.id}-events.jsonl"
        expected_files[staged_event_name] = event_hash

        # If supersede, stage updated predecessor
        staged_pred_name = None
        if pred_card:
            updated_pred = MemoryCard(
                id=pred_card.id,
                title=pred_card.title,
                summary=pred_card.summary,
                tags=pred_card.tags,
                status=CardStatus.SUPERSEDED,
                decision=pred_card.decision,
                reason=pred_card.reason,
                source_refs=pred_card.source_refs,
                created_at=pred_card.created_at,
                updated_at=datetime.now(timezone.utc).isoformat(),
                revision=pred_card.revision + 1,
                body_markdown=pred_card.body_markdown,
                supersedes=pred_card.supersedes,
                superseded_by=card.id,
            )
            rendered_pred = updated_pred.render_markdown()
            pred_hash = hashlib.sha256(rendered_pred.encode("utf-8")).hexdigest()
            staged_pred_name = f"staged-{tx_id}-{pred_card.id}-superseded.md"
            expected_files[staged_pred_name] = pred_hash

        # Write transaction intent
        intent_data = {
            "tx_id": tx_id,
            "status": "STAGED",
            "action_type": proposal.action_type,
            "card_id": card.id,
            "predecessor_id": card.supersedes,
            "expected_predecessor_revision": proposal.expected_revision,
            "expected_files": expected_files,
            "actor": actor,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        intent_json = json.dumps(intent_data, indent=2)
        intent_file = self.adapter.create_file(
            name=f"staged-tx-{tx_id}.json",
            content=intent_json,
            parent_id=root_folder.file_id,
            mime_type="application/json",
        )
        staged_files_info.append(intent_file)

        # Upload staged payload files
        f1 = self.adapter.create_file(
            name=staged_card_name,
            content=rendered_card,
            parent_id=root_folder.file_id,
            mime_type="text/markdown",
        )
        staged_files_info.append(f1)

        f2 = self.adapter.create_file(
            name=staged_event_name,
            content=event_line,
            parent_id=root_folder.file_id,
            mime_type="application/jsonl",
        )
        staged_files_info.append(f2)

        if pred_card and staged_pred_name:
            f3 = self.adapter.create_file(
                name=staged_pred_name,
                content=rendered_pred,
                parent_id=root_folder.file_id,
                mime_type="text/markdown",
            )
            staged_files_info.append(f3)

        return {
            "tx_id": tx_id,
            "status": "STAGED",
            "card_id": card.id,
            "staged_files": [f.to_dict() for f in staged_files_info],
            "expected_files": expected_files,
        }

    def commit_transaction(
        self,
        tx_id: str,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Commit a previously staged transaction with strict pre-promotion validation and journaling."""
        if not self.is_designated_writer:
            raise PermissionError(
                "Multi-writer concurrency rejected: this client is not the designated single writer."
            )

        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
        intent_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"staged-tx-{tx_id}.json")
        if not intent_files:
            raise FileNotFoundError(f"Staged transaction manifest 'staged-tx-{tx_id}.json' not found.")

        intent_raw = self.adapter.get_file_content(intent_files[0].file_id)
        intent = json.loads(intent_raw)
        if intent.get("status") != "STAGED":
            raise StorageInconsistentError(f"Transaction {tx_id} is in status '{intent.get('status')}', expected 'STAGED'.")

        expected_files = intent.get("expected_files", {})
        if not expected_files:
            raise StorageInconsistentError(f"Transaction {tx_id} contains no expected staged files manifest.")

        # --- STEP 1: STRICT PRE-PROMOTION VALIDATION ---
        # Validate that EVERY expected staged file exists and its content hash matches expected SHA-256
        # MUST occur BEFORE any canonical file is created or updated.
        verified_staged_payloads: Dict[str, str] = {}
        for fname, expected_hash in expected_files.items():
            f_list = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=fname)
            if not f_list:
                raise StorageInconsistentError(
                    f"Pre-promotion validation failed: Required staged payload file '{fname}' missing from storage. "
                    "Failing closed before modifying any canonical files."
                )
            content = self.adapter.get_file_content(f_list[0].file_id)
            actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if actual_hash != expected_hash:
                raise StorageInconsistentError(
                    f"Pre-promotion validation failed: Digest mismatch on required staged payload '{fname}'. "
                    f"Expected sha256:{expected_hash}, got sha256:{actual_hash}. "
                    "Failing closed before modifying any canonical files."
                )
            verified_staged_payloads[fname] = content

        card_id = intent["card_id"]
        staged_card_name = f"staged-{tx_id}-{card_id}.md"
        if staged_card_name not in verified_staged_payloads:
            raise StorageInconsistentError(
                f"Pre-promotion validation failed: Staged card payload '{staged_card_name}' missing. "
                "Failing closed before modifying any canonical files."
            )

        staged_event_name = f"staged-{tx_id}-{card_id}-events.jsonl"
        if staged_event_name not in verified_staged_payloads:
            raise StorageInconsistentError(
                f"Pre-promotion validation failed: Staged event payload '{staged_event_name}' missing. "
                "Failing closed before modifying any canonical files."
            )

        pred_id = intent.get("predecessor_id")
        if pred_id:
            staged_pred_name = f"staged-{tx_id}-{pred_id}-superseded.md"
            if staged_pred_name not in verified_staged_payloads:
                raise StorageInconsistentError(
                    f"Pre-promotion validation failed: Staged predecessor payload '{staged_pred_name}' missing. "
                    "Failing closed before modifying any canonical files."
                )

        # --- STEP 2: PROMOTION JOURNALING ---
        # Journal begins: records that canonical promotion has commenced
        journal_name = f"journal-tx-{tx_id}.json"
        promoted_canonical_files = []
        journal_data = {
            "tx_id": tx_id,
            "status": "PROMOTING",
            "card_id": card_id,
            "predecessor_id": pred_id,
            "promoted_canonical_files": promoted_canonical_files,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        journal_file = self.adapter.create_file(
            name=journal_name,
            content=json.dumps(journal_data, indent=2),
            parent_id=root_folder.file_id,
            mime_type="application/json",
        )

        canonical_files_written = []

        try:
            # Promote card file
            card_content = verified_staged_payloads[staged_card_name]
            existing_card = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card_id}.md")
            if existing_card:
                c_info = self.adapter.update_file(existing_card[0].file_id, card_content)
            else:
                c_info = self.adapter.create_file(f"{card_id}.md", card_content, parent_id=root_folder.file_id)
            canonical_files_written.append(c_info)
            promoted_canonical_files.append(f"{card_id}.md")

            # Update journal after card promotion
            journal_data["promoted_canonical_files"] = list(promoted_canonical_files)
            self.adapter.update_file(journal_file.file_id, json.dumps(journal_data, indent=2))

            # Promote event file
            new_event_line = verified_staged_payloads[staged_event_name]
            existing_event = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card_id}-events.jsonl")
            if existing_event:
                cur_event_content = self.adapter.get_file_content(existing_event[0].file_id)
                e_info = self.adapter.update_file(existing_event[0].file_id, cur_event_content + new_event_line)
            else:
                e_info = self.adapter.create_file(
                    f"{card_id}-events.jsonl", new_event_line, parent_id=root_folder.file_id, mime_type="application/jsonl"
                )
            canonical_files_written.append(e_info)
            promoted_canonical_files.append(f"{card_id}-events.jsonl")

            # Update journal after event promotion
            journal_data["promoted_canonical_files"] = list(promoted_canonical_files)
            self.adapter.update_file(journal_file.file_id, json.dumps(journal_data, indent=2))

            # Promote predecessor if supersede
            if pred_id:
                pred_content = verified_staged_payloads[f"staged-{tx_id}-{pred_id}-superseded.md"]
                existing_pred = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{pred_id}.md")
                if existing_pred:
                    p_info = self.adapter.update_file(existing_pred[0].file_id, pred_content)
                    canonical_files_written.append(p_info)
                else:
                    p_info = self.adapter.create_file(f"{pred_id}.md", pred_content, parent_id=root_folder.file_id)
                    canonical_files_written.append(p_info)
                promoted_canonical_files.append(f"{pred_id}.md")

                # Predecessor event log
                pred_event_line = json.dumps({
                    "card_id": pred_id,
                    "actor": actor,
                    "action": "superseded",
                    "superseded_by": card_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }) + "\n"
                existing_pred_event = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{pred_id}-events.jsonl")
                if existing_pred_event:
                    cur_pe = self.adapter.get_file_content(existing_pred_event[0].file_id)
                    pe_info = self.adapter.update_file(existing_pred_event[0].file_id, cur_pe + pred_event_line)
                    canonical_files_written.append(pe_info)
                else:
                    pe_info = self.adapter.create_file(
                        f"{pred_id}-events.jsonl", pred_event_line, parent_id=root_folder.file_id, mime_type="application/jsonl"
                    )
                    canonical_files_written.append(pe_info)
                promoted_canonical_files.append(f"{pred_id}-events.jsonl")

                # Update journal after predecessor promotion
                journal_data["promoted_canonical_files"] = list(promoted_canonical_files)
                self.adapter.update_file(journal_file.file_id, json.dumps(journal_data, indent=2))

            # Write commit receipt
            commit_receipt = {
                "tx_id": tx_id,
                "status": "COMMITTED",
                "action_type": intent["action_type"],
                "card_id": card_id,
                "predecessor_id": pred_id,
                "actor": actor,
                "committed_at": datetime.now(timezone.utc).isoformat(),
                "canonical_files": [f.to_dict() for f in canonical_files_written],
            }
            receipt_json = json.dumps(commit_receipt, indent=2)
            receipt_file = self.adapter.create_file(
                name=f"committed-tx-{tx_id}.json",
                content=receipt_json,
                parent_id=root_folder.file_id,
                mime_type="application/json",
            )

            # Update journal status to COMPLETED
            journal_data["status"] = "COMPLETED"
            self.adapter.update_file(journal_file.file_id, json.dumps(journal_data, indent=2))

            return {
                "tx_id": tx_id,
                "status": "COMMITTED",
                "card_id": card_id,
                "commit_receipt_id": receipt_file.file_id,
                "canonical_files": [f.to_dict() for f in canonical_files_written],
            }
        except Exception:
            # If an exception occurred during promotion, journal already records promoted_canonical_files
            raise

    def abort_uncommitted_transaction(
        self,
        tx_id: str,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Abort an uncommitted/interrupted staged transaction, preventing partial promotion whitewash."""
        if not self.is_designated_writer:
            raise PermissionError("Only designated writer can abort uncommitted transactions.")

        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)

        # Check if promotion journal exists and if canonical files were already promoted
        promoted_files = []
        journal_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"journal-tx-{tx_id}.json")
        if journal_files:
            try:
                j_raw = self.adapter.get_file_content(journal_files[0].file_id)
                j_data = json.loads(j_raw)
                promoted_files = j_data.get("promoted_canonical_files", [])
            except Exception:
                pass

        # If canonical promotion already started, the abort cannot declare a clean state
        is_partial_unresolved = len(promoted_files) > 0
        abort_status = "ABORTED_PARTIAL_PROMOTION_UNRESOLVED" if is_partial_unresolved else "ABORTED"

        abort_data = {
            "tx_id": tx_id,
            "status": abort_status,
            "partial_promotion_unresolved": is_partial_unresolved,
            "promoted_canonical_files": promoted_files,
            "actor": actor,
            "aborted_at": datetime.now(timezone.utc).isoformat(),
        }
        f = self.adapter.create_file(
            name=f"aborted-tx-{tx_id}.json",
            content=json.dumps(abort_data, indent=2),
            parent_id=root_folder.file_id,
            mime_type="application/json",
        )
        return {
            "tx_id": tx_id,
            "status": abort_status,
            "partial_promotion_unresolved": is_partial_unresolved,
            "promoted_canonical_files": promoted_files,
            "file_id": f.file_id,
        }

    def read_card_with_provenance(self, card_id: str) -> Dict[str, Any]:
        """Read a canonical card with verified provenance, link states, and unknown disclaimer.
        
        Fails closed with StorageInconsistentError if storage contains corrupted partial promotion.
        """
        root_folder = self.adapter.get_or_create_root_folder(self.folder_name)
        recovery_status = self.check_recovery_status(root_folder.file_id)

        # FAIL CLOSED: Reject reads if incomplete partial promotion exists in storage
        if recovery_status["partial_promotion_detected"]:
            raise StorageInconsistentError(
                f"Storage read rejected: Incomplete partial promotion detected in transaction(s) "
                f"{recovery_status['partial_promotion_tx_ids']}. Storage is in corrupted split state."
            )

        card_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card_id}.md")
        if not card_files:
            raise FileNotFoundError(f"Card '{card_id}.md' not found in Drive folder {self.folder_name}")

        card_raw = self.adapter.get_file_content(card_files[0].file_id)
        card = MemoryCard.parse_markdown(card_raw)

        # Predecessor link state check
        pred_link_state = "none_recorded"
        pred_card_data = None
        if card.supersedes:
            pred_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card.supersedes}.md")
            if not pred_files:
                pred_link_state = "missing"
            else:
                try:
                    p_raw = self.adapter.get_file_content(pred_files[0].file_id)
                    p_card = MemoryCard.parse_markdown(p_raw)
                    pred_card_data = p_card.to_dict()
                    pred_link_state = "available"
                except Exception:
                    pred_link_state = "unreadable"

        # Successor link state check
        succ_link_state = "none_recorded"
        succ_card_data = None
        if card.status == CardStatus.SUPERSEDED and card.superseded_by:
            succ_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card.superseded_by}.md")
            if not succ_files:
                succ_link_state = "missing"
            else:
                try:
                    s_raw = self.adapter.get_file_content(succ_files[0].file_id)
                    s_card = MemoryCard.parse_markdown(s_raw)
                    succ_card_data = s_card.to_dict()
                    succ_link_state = "available"
                except Exception:
                    succ_link_state = "unreadable"

        # Read history events if available
        events = []
        event_files = self.adapter.list_files(parent_id=root_folder.file_id, name_filter=f"{card_id}-events.jsonl")
        if event_files:
            try:
                ev_raw = self.adapter.get_file_content(event_files[0].file_id)
                for line in ev_raw.strip().split("\n"):
                    if line.strip():
                        events.append(json.loads(line))
            except Exception:
                pass

        warnings = []
        if pred_link_state in ("missing", "unreadable"):
            warnings.append(f"Predecessor link '{card.supersedes}' is {pred_link_state}.")
        if succ_link_state in ("missing", "unreadable"):
            warnings.append(f"Successor link '{card.superseded_by}' is {succ_link_state}.")
        if recovery_status["is_interrupted"]:
            warnings.append(f"Storage contains uncommitted interrupted transaction(s): {recovery_status['uncommitted_tx_ids']}.")

        return {
            "card": card.to_dict(),
            "status": card.status.value,
            "predecessor_link_state": pred_link_state,
            "predecessor_card": pred_card_data,
            "successor_link_state": succ_link_state,
            "successor_card": succ_card_data,
            "history_events": events,
            "sources": [s.to_dict() for s in card.source_refs],
            "unknown_successor_disclaimer": "Absence of unknown successors cannot be proven. An out-of-band update or unindexed revision may exist.",
            "warnings": warnings,
            "storage_clean": recovery_status["clean_state"],
        }

