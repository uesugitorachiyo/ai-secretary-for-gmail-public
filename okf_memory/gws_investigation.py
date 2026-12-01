"""Investigation and validation tooling for Google Workspace CLI (GWS CLI) Drive connection."""

import shutil
import subprocess
import json
import re
from urllib.parse import urlsplit
from typing import Dict, Any, Optional


def check_gws_installed() -> Dict[str, Any]:
    """Check whether gws CLI binary exists and query its version."""
    bin_path = shutil.which("gws")
    if not bin_path:
        return {
            "installed": False,
            "binary_path": None,
            "version": None,
            "notes": "gws CLI binary not found in PATH",
        }

    try:
        res = subprocess.run([bin_path, "--version"], capture_output=True, text=True, check=True)
        version_line = res.stdout.strip()
        if not re.fullmatch(r"gws [0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9._-]+)?", version_line):
            version_line = None
        return {
            "installed": True,
            "binary_path": bin_path,
            "version": version_line,
            "notes": "Binary found and responsive",
        }
    except Exception as e:
        return {
            "installed": True,
            "binary_path": bin_path,
            "version": None,
            "error": "Unable to inspect the GWS CLI version.",
        }


def check_gws_auth_status() -> Dict[str, Any]:
    """Inspect local GWS auth status without requesting new credentials."""
    bin_path = shutil.which("gws")
    if not bin_path:
        return {"status": "error", "error": "gws binary not found"}

    try:
        res = subprocess.run([bin_path, "auth", "status"], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        return {
            "status": "ok",
            "auth_method": data.get("auth_method") if data.get("auth_method") in ("oauth2", "keyring", "none") else "unknown",
            "storage": data.get("storage") if data.get("storage") in ("file", "keyring", "none") else "unknown",
            "token_cache_exists": data.get("token_cache_exists") if isinstance(data.get("token_cache_exists"), bool) else None,
        }
    except Exception as e:
        return {"status": "error", "error": "Unable to inspect GWS authentication status."}


def run_gws_drive_dry_run() -> Dict[str, Any]:
    """Execute a local dry-run of 'gws drive files list' without making cloud API calls."""
    bin_path = shutil.which("gws")
    if not bin_path:
        return {"dry_run_success": False, "error": "gws binary not found"}

    try:
        cmd = [bin_path, "drive", "files", "list", "--dry-run"]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        parsed = json.loads(res.stdout)
        url = urlsplit(parsed.get("url", ""))
        if parsed.get("method") != "GET" or url.scheme != "https" or url.netloc != "www.googleapis.com" or url.path != "/drive/v3/files":
            return {"dry_run_success": False, "error": "Unexpected GWS dry-run response."}
        return {
            "dry_run_success": True,
            "command": "gws drive files list --dry-run",
            "output": {"method": "GET", "url": "https://www.googleapis.com/drive/v3/files"},
        }
    except Exception:
        return {"dry_run_success": False, "error": "Unable to inspect the GWS dry-run response."}


def get_oauth_scope_analysis() -> Dict[str, Any]:
    """Return documented OAuth scopes, least-privilege recommendations, and consent flow."""
    return {
        "scopes": {
            "least_privilege_recommended": {
                "scope": "https://www.googleapis.com/auth/drive.file",
                "name": "drive.file",
                "description": "Per-file access: View and manage Google Drive files and folders that you have opened or created with this app.",
                "pros": "Does not grant access to user's unrelated personal or private Drive files. Safest option for agent integration.",
                "cons": "Only sees files created by the app or explicitly opened with it. A pre-existing folder or file created out-of-band cannot be seen unless created or shared with the app.",
            },
            "read_only": {
                "scope": "https://www.googleapis.com/auth/drive.readonly",
                "name": "drive.readonly",
                "description": "View the files in your Google Drive without write capability.",
                "pros": "Prevents any accidental write or deletion.",
                "cons": "Cannot commit new cards or updates to Drive.",
            },
            "full_drive_overprivileged": {
                "scope": "https://www.googleapis.com/auth/drive",
                "name": "drive (broad)",
                "description": "See, edit, create, and delete all of your Google Drive files.",
                "pros": "Can access any folder by ID or name regardless of creator.",
                "cons": "Overprivileged; violates least-privilege principle; risks unintended modification of private files.",
            },
        },
        "consent_flow_instructions": [
            "1. Run CLI command in an interactive terminal: `gws auth login --scopes https://www.googleapis.com/auth/drive.file`",
            "2. GWS CLI opens a local loopback server and launches the default web browser to the Google OAuth2 consent screen.",
            "3. The user logs in to their authorized Google account and reviews the permissions requested ('See, edit, create, and delete only the specific Google Drive files you use with this app').",
            "4. The user clicks 'Allow' on the consent screen.",
            "5. Google redirects to the local loopback server with the authorization code, and GWS CLI exchanges it for access and refresh tokens.",
            "6. GWS stores encrypted credentials locally in `~/.config/gws/credentials.enc` using the OS keyring.",
            "7. Verify connection safely with non-modifying command: `gws drive files list --dry-run` and `gws auth status`.",
        ],
        "security_boundaries": [
            "No cloud write is executed autonomously by the agent.",
            "Account email addresses and tokens must never be written into source files, examples, or logs.",
            "A Google Drive folder name is not a security boundary; API access is governed strictly by OAuth scopes and file ownership.",
        ],
    }
