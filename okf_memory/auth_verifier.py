"""Google Workspace CLI (GWS) Auth Verifier.

Provides secret-safe, preliminary heuristic inspection of Google Workspace CLI
authentication metadata via 'gws auth status'.

CRITICAL ARCHITECTURAL BOUNDARIES & PRIVACY INVARIANTS:
1. Preliminary Metadata Only (No Subprocess Binding):
   'gws auth status' provides a point-in-time heuristic inspection of local configuration
   and Google token health. Separate CLI subprocess invocations do NOT share in-memory session
   state or token caches. Subprocesses inherit environment variables that may diverge,
   OAuth access tokens can refresh out-of-process, and user credentials may change out-of-band.
   Preliminary auth status metadata therefore CANNOT prove, guarantee, or bind which token
   or account subsequent Drive CLI commands will actually use.
2. Hard-Disabled Live Operations:
   ALL live Drive operations remain strictly hard-disabled. Neither preliminary status checks,
   nor synthetic test responses, nor caller-asserted strings can enable live operations.
3. Strict Privacy & Zero Account Leakage:
   Account identifiers (emails, usernames, IDs) are NEVER emitted in serialized output or
   diagnostic messages—partial email masking is prohibited because it still reveals account/domain info.
   All untrusted subprocess stderr and token_error contents are completely discarded and replaced
   with fixed generic messages (never interpolated) because regex redaction cannot prove
   arbitrary error text is safe against unknown secret or identifier formats.
"""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional


class GWSVerificationError(Exception):
    """Base exception for GWS auth verification failures."""
    pass


class GWSUnauthenticatedError(GWSVerificationError):
    """GWS is not authenticated (auth_method='none' or credential_source='none')."""
    pass


class GWSTokenInvalidError(GWSVerificationError):
    """OAuth token is reported invalid, expired, or revoked by Google."""
    pass


class GWSAccountMismatchError(GWSVerificationError):
    """Authenticated account does not match the intended account."""
    pass


class GWSScopeMismatchError(GWSVerificationError):
    """Granted OAuth scopes do not include the required scope."""
    pass


class GWSExecutionError(GWSVerificationError):
    """Failed to execute 'gws auth status' subprocess or parse its output."""
    pass


def mask_email(email: Optional[str]) -> str:
    """Mask an email address (utility helper; omitted from diagnostics for zero account leakage)."""
    if not email:
        return "(none)"
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


@dataclass
class VerifiedTokenContext:
    """Represents a preliminary heuristic inspection of token metadata."""
    is_verified: bool
    account_identity: Optional[str]
    granted_scopes: List[str]
    credential_source: str
    auth_method: str
    token_valid: bool
    verified_at: str
    diagnostic_message: str
    is_synthetic: bool = False
    error_reason: Optional[str] = None
    config_dir: Optional[str] = None
    preliminary_only: bool = True

    def has_scope(self, scope: str) -> bool:
        """Check if a specific scope is in the granted scopes."""
        norm_scope = scope.strip().rstrip("/")
        for s in self.granted_scopes:
            if s.strip().rstrip("/") == norm_scope:
                return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        """Return secret-safe dictionary representation.
        
        Strict Privacy: Oromits account identifiers entirely (no raw or partially masked emails).
        """
        safe_scopes = {
            "https://www.googleapis.com/auth/drive.file", "openid", "email", "profile",
            "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/userinfo.profile",
        }
        return {
            "is_verified": self.is_verified,
            "granted_scopes": [scope if isinstance(scope, str) and scope in safe_scopes else "<unrecognized>"
                               for scope in self.granted_scopes] if isinstance(self.granted_scopes, list) else [],
            "credential_source": self.credential_source if self.credential_source in ("file", "keyring", "none", "unknown") else "unknown",
            "auth_method": self.auth_method if self.auth_method in ("oauth2", "keyring", "none", "unknown") else "unknown",
            "token_valid": self.token_valid,
            "verified_at": self.verified_at,
            "diagnostic_message": "Required scope is missing." if self.error_reason == "scope_deficit" else self.diagnostic_message,
            "is_synthetic": self.is_synthetic,
            "error_reason": self.error_reason,
            "preliminary_only": True,
        }


class GWSAuthVerifier:
    """Secret-safe preliminary verifier for Google Workspace CLI authentication.
    
    LIMITATION NOTICE:
    Performs preliminary point-in-time heuristic inspection only. Does not guarantee
    or prove that subsequent CLI subprocesses use the same token or that writes are safe.
    """

    def __init__(
        self,
        bin_path: Optional[str] = None,
        config_dir: Optional[str] = None,
        env_overrides: Optional[Dict[str, str]] = None,
    ):
        self.bin_path = bin_path or shutil.which("gws") or "gws"
        self.config_dir = config_dir
        self.env_overrides = env_overrides or {}

    def get_execution_env(self) -> Dict[str, str]:
        """Construct the subprocess execution environment for GWS CLI status checks."""
        env = dict(os.environ)
        if self.config_dir:
            env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = self.config_dir
        env.update(self.env_overrides)
        return env

    def verify(
        self,
        intended_account: Optional[str] = None,
        required_scope: Optional[str] = None,
        synthetic_response: Optional[Dict[str, Any]] = None,
    ) -> VerifiedTokenContext:
        """Perform preliminary inspection of token health, identity, and scopes.
        
        If synthetic_response is provided, validates the structure offline without
        making external subprocess or network calls, and marks the result is_synthetic=True.
        All untrusted stderr and token error strings are strictly discarded and replaced with
        fixed generic messages (no interpolation).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        is_synthetic = synthetic_response is not None

        if is_synthetic:
            raw_data = synthetic_response or {}
        else:
            if not shutil.which(self.bin_path):
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=[],
                    credential_source="none",
                    auth_method="none",
                    token_valid=False,
                    verified_at=now_iso,
                    diagnostic_message="gws CLI binary not found on PATH.",
                    is_synthetic=False,
                    error_reason="binary_not_found",
                    config_dir=self.config_dir,
                )

            try:
                cmd = [self.bin_path, "auth", "status"]
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    env=self.get_execution_env(),
                    timeout=15,
                )
                if res.returncode != 0:
                    # FIXED GENERIC MESSAGE: Never interpolate untrusted res.stderr
                    return VerifiedTokenContext(
                        is_verified=False,
                        account_identity=None,
                        granted_scopes=[],
                        credential_source="unknown",
                        auth_method="none",
                        token_valid=False,
                        verified_at=now_iso,
                        diagnostic_message=f"gws auth status check failed (exit code {res.returncode}).",
                        is_synthetic=False,
                        error_reason="subprocess_failed",
                        config_dir=self.config_dir,
                    )
                raw_data = json.loads(res.stdout)
            except subprocess.TimeoutExpired:
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=[],
                    credential_source="unknown",
                    auth_method="none",
                    token_valid=False,
                    verified_at=now_iso,
                    diagnostic_message="gws auth status check timed out.",
                    is_synthetic=False,
                    error_reason="timeout",
                    config_dir=self.config_dir,
                )
            except Exception:
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=[],
                    credential_source="unknown",
                    auth_method="none",
                    token_valid=False,
                    verified_at=now_iso,
                    diagnostic_message="Failed to execute or parse gws auth status response.",
                    is_synthetic=False,
                    error_reason="parse_error",
                    config_dir=self.config_dir,
                )

        # 1. Check unauthenticated state
        auth_method = raw_data.get("auth_method", "none")
        credential_source = raw_data.get("credential_source", "none")
        if auth_method == "none" or credential_source == "none":
            return VerifiedTokenContext(
                is_verified=False,
                account_identity=None,
                granted_scopes=[],
                credential_source=credential_source,
                auth_method=auth_method,
                token_valid=False,
                verified_at=now_iso,
                diagnostic_message=(
                    "GWS CLI is unauthenticated. Interactive human user consent is required. "
                    "Prerequisite: run 'gws auth login' in an interactive terminal."
                ),
                is_synthetic=is_synthetic,
                error_reason="unauthenticated",
                config_dir=self.config_dir,
            )

        # 2. Check token validity / expiration / revocation
        token_valid = bool(raw_data.get("token_valid", False))
        token_error = raw_data.get("token_error") or raw_data.get("error_description")
        if not token_valid or token_error:
            # FIXED GENERIC MESSAGE: Never interpolate untrusted token_error content
            return VerifiedTokenContext(
                is_verified=False,
                account_identity=None,
                granted_scopes=raw_data.get("scopes", []),
                credential_source=credential_source,
                auth_method=auth_method,
                token_valid=False,
                verified_at=now_iso,
                diagnostic_message="OAuth token is reported invalid or expired by authorization server.",
                is_synthetic=is_synthetic,
                error_reason="token_invalid",
                config_dir=self.config_dir,
            )

        # 3. Check account identity binding (compare internally, but NEVER emit in diagnostics)
        token_email = raw_data.get("email")
        if intended_account:
            if not token_email:
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=raw_data.get("scopes", []),
                    credential_source=credential_source,
                    auth_method=auth_method,
                    token_valid=True,
                    verified_at=now_iso,
                    diagnostic_message="Target account verification requested, but token metadata omits user account.",
                    is_synthetic=is_synthetic,
                    error_reason="account_omitted",
                    config_dir=self.config_dir,
                )
            if token_email.strip().lower() != intended_account.strip().lower():
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=raw_data.get("scopes", []),
                    credential_source=credential_source,
                    auth_method=auth_method,
                    token_valid=True,
                    verified_at=now_iso,
                    diagnostic_message="Account mismatch: Token account does not match the intended account.",
                    is_synthetic=is_synthetic,
                    error_reason="account_mismatch",
                    config_dir=self.config_dir,
                )

        # 4. Check effective granted scopes binding
        granted_scopes = raw_data.get("scopes", [])
        if required_scope:
            norm_required = required_scope.strip().rstrip("/")
            norm_granted = [s.strip().rstrip("/") for s in granted_scopes]
            if norm_required not in norm_granted:
                return VerifiedTokenContext(
                    is_verified=False,
                    account_identity=None,
                    granted_scopes=granted_scopes,
                    credential_source=credential_source,
                    auth_method=auth_method,
                    token_valid=True,
                    verified_at=now_iso,
                    diagnostic_message=(
                        f"Scope deficit: Required scope '{required_scope}' is missing from granted scopes."
                    ),
                    is_synthetic=is_synthetic,
                    error_reason="scope_deficit",
                    config_dir=self.config_dir,
                )

        # 5. Preliminary verification passed (metadata check only; zero account identifiers emitted)
        synthetic_tag = " [SYNTHETIC OFFLINE TEST]" if is_synthetic else ""
        return VerifiedTokenContext(
            is_verified=True,
            account_identity=None,
            granted_scopes=granted_scopes,
            credential_source=credential_source,
            auth_method=auth_method,
            token_valid=True,
            verified_at=now_iso,
            diagnostic_message=(
                f"Preliminary check: token valid with required scopes.{synthetic_tag} "
                "(Note: Preliminary metadata only; does not prove or bind subsequent subprocess commands)."
            ),
            is_synthetic=is_synthetic,
            error_reason=None,
            config_dir=self.config_dir,
            preliminary_only=True,
        )
