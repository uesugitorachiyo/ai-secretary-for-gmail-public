"""Fail when a repository file contains a word from the owner's private word list.

The list is a plain text file, one word or phrase per line, matched case-insensitively. Blank lines and lines
starting with "#" are ignored. It is found in this order:

1. the path in the environment variable SECRETARY_PRIVATE_TERMS
2. ../private/private-terms.txt, next to the repository folder

With no list, the check is skipped: a fresh clone has none. The output names the file, the line and the term's
line number in the list, never the term itself, so the private words do not spread into logs.

    python3 tools/check_private_terms.py            # every tracked file, as in the working tree
    python3 tools/check_private_terms.py --staged   # the staged version of every staged file (pre-commit hook)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_TERMS = REPO.parent / "private" / "private-terms.txt"


def terms_path() -> Path | None:
    configured = os.environ.get("SECRETARY_PRIVATE_TERMS")
    path = Path(configured) if configured else DEFAULT_TERMS
    return path if path.is_file() else None


def load_terms(path: Path) -> list[tuple[int, str]]:
    """Returns (line number in the list, lowercased term) pairs."""
    terms = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        term = line.strip()
        if term and not term.startswith("#"):
            terms.append((number, term.lower()))
    return terms


def find_hits(terms: list[tuple[int, str]], files: dict[str, bytes]) -> list[tuple[str, int, int]]:
    """Returns (file, line, term line number) for each line containing a term. Binary files are skipped."""
    hits = []
    for name, data in sorted(files.items()):
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace").lower()
        for line_number, line in enumerate(text.splitlines(), 1):
            for term_number, term in terms:
                if term in line:
                    hits.append((name, line_number, term_number))
    return hits


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True).stdout


def tracked_files() -> dict[str, bytes]:
    files = {}
    for name in _git("ls-files", "-z").decode().split("\0"):
        path = REPO / name
        if name and path.is_file() and not path.is_symlink():
            files[name] = path.read_bytes()
    return files


def staged_files() -> dict[str, bytes]:
    files = {}
    names = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").decode().split("\0")
    for name in names:
        if name:
            files[name] = _git("show", ":" + name)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--staged", action="store_true", help="check the staged version of staged files")
    args = parser.parse_args(argv)
    path = terms_path()
    if path is None:
        print("Private word check skipped: no private word list found.")
        return 0
    terms = load_terms(path)
    hits = find_hits(terms, staged_files() if args.staged else tracked_files())
    for name, line, term_number in hits:
        print(f"{name}:{line}: contains private word #{term_number} from the private word list")
    if hits:
        print(f"Private word check failed: {len(hits)} line(s). Remove the private details before committing.")
        return 1
    print(f"Private word check passed: {len(terms)} words checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
