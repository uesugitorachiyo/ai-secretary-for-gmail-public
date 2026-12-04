"""Run security checks against the exact checked-out Git revision."""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def check(*args: str) -> None:
    subprocess.run(args, check=True)


def object_id(value: str) -> str:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise ValueError("Expected a full Git object ID.")
    return value


def hook_range(remote: str, url: str) -> tuple[str, str]:
    updates = [line.split() for line in sys.stdin if line.strip()]
    if not updates:
        raise SystemExit(0)
    if remote != "origin" or url != git("remote", "get-url", "--push", "origin"):
        raise ValueError("The installed gate supports the enrolled origin.")
    if len(updates) != 1 or len(updates[0]) != 4:
        raise ValueError("Push one reviewed branch at a time.")
    _, head, destination, base = updates[0]
    head, base = object_id(head), object_id(base)
    if not destination.startswith("refs/heads/") or not head.strip("0"):
        raise ValueError("This gate supports branch creation and fast-forward updates.")
    if not base.strip("0"):
        remote_head = git("ls-remote", "--exit-code", url, "HEAD").split()
        base = object_id(remote_head[0])
    return base, head


def verify_review(head: str) -> None:
    trailers = git("show", "-s", "--format=%(trailers:only,unfold)", head).splitlines()
    for field in ("Standards", "Checks", "Fixes", "Remaining", "Gate"):
        key = f"Security-{field}:"
        values = [line[len(key):].strip() for line in trailers if line.startswith(key)]
        if len(values) != 1 or not values[0] or (field == "Gate" and values[0] != "pass"):
            raise ValueError(f"Missing or invalid review trailer {key}")


PUBLISHED_ROOTS = {"apps-script", "docs", "fixtures", "okf_memory", "tests", "tools", "scripts"}
PUBLISHED_FILES = {".gitignore", ".github/workflows/security.yml", "LICENSE", "README.md", "SECURITY.md"}
PRIVATE_COMPONENTS = {"private", "secrets", "test-output", ".codex", ".claude", ".agents", ".env"}


def verify_public_paths(base: str, head: str) -> None:
    for commit in git("rev-list", f"{base}..{head}").splitlines():
        names = subprocess.check_output(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", commit]
        )
        for name in filter(None, names.decode("utf-8").split(chr(0))):
            path = Path(name)
            if (name not in PUBLISHED_FILES and path.parts[0] not in PUBLISHED_ROOTS) or \
                    PRIVATE_COMPONENTS.intersection(part.lower() for part in path.parts):
                raise ValueError("An outgoing path is outside the publication allowlist.")
            classification = subprocess.run(
                ["git", "check-ignore", "--quiet", "--no-index", "--", name], check=False
            )
            if classification.returncode != 1:
                raise ValueError("An outgoing path is ignored or could not be checked.")


def verify_dependencies() -> None:
    # Runtime Python uses only the standard library and its own package.
    allowed = set(sys.stdlib_module_names) | {"okf_memory", "__future__"}
    for source in Path("okf_memory").glob("**/*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            if any(name.partition(".")[0] not in allowed and name != "fixtures.fictional_dataset" for name in names):
                raise ValueError(f"Declare and audit the new runtime dependency in {source}.")
    # Apps Script uses Google-managed services. Reject new package manifests
    # until their direct and transitive dependencies are enrolled in this gate.
    manifests = {"package.json", "requirements.txt", "pyproject.toml", "Pipfile", "uv.lock"}
    if any(Path(name).name in manifests for name in git("ls-files").splitlines()):
        raise ValueError("Audit the newly declared dependency profile before publishing.")


def run(base: str, head: str, require_review: bool) -> None:
    base, head = object_id(base), object_id(head)
    if git("rev-parse", "HEAD") != head or git("status", "--porcelain"):
        raise ValueError("Check out the exact outgoing tip in a clean worktree.")
    check("git", "merge-base", "--is-ancestor", base, head)
    if require_review:
        verify_review(head)
    verify_public_paths(base, head)
    check("gitleaks", "git", "--redact=100", "--no-banner",
          f"--log-opts={base}..{head}", ".")
    verify_dependencies()
    check("node", "apps-script/worker/worker.test.cjs")
    print("Security gate passed.")


def main() -> None:
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest="mode", required=True)
    hook = modes.add_parser("hook")
    hook.add_argument("remote")
    hook.add_argument("url")
    ci = modes.add_parser("ci")
    ci.add_argument("base")
    ci.add_argument("head")
    ci.add_argument("--merged-push", action="store_true")
    args = parser.parse_args()
    try:
        if args.mode == "hook":
            run(*hook_range(args.remote, args.url), require_review=True)
        else:
            run(args.base, args.head, require_review=not args.merged_push)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Security gate blocked ({type(error).__name__}): "
                 + (str(error) if isinstance(error, ValueError) else
                    "a required tool or check failed. See the check output."))


if __name__ == "__main__":
    main()
