"""Storage layer for OKF memory filesystem layout."""

from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
import json
import re
import hashlib
import os
import shutil
import tempfile
from datetime import datetime, timezone
from .models import (
    MemoryCard,
    HistoryEvent,
    SCHEMA_VERSION,
    CardStatus,
    ConcurrentWriterLockError,
    StorageInconsistentError,
)


class OKFStorage:
    def __init__(self, root_dir: Path):
        self.root_dir = Path(root_dir).resolve()
        self.cards_dir = self.root_dir / "cards"
        self.history_dir = self.root_dir / "history"
        self.index_file = self.root_dir / "index.md"
        self.schema_file = self.root_dir / "schema-version.json"
        self.lock_file = self.root_dir / ".write.lock"
        self.journal_file = self.root_dir / ".transaction-journal.json"
        self.backup_dir = self.root_dir / ".tx-backup"

    def is_initialized(self) -> bool:
        return (
            self.root_dir.is_dir()
            and self.cards_dir.is_dir()
            and self.history_dir.is_dir()
            and self.index_file.is_file()
            and self.schema_file.is_file()
        )

    def initialize(self) -> bool:
        """Initialize the storage directory idempotently.
        
        Returns True if newly created, False if already initialized.
        """
        self.cards_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.history_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        newly_created = False
        if not self.schema_file.exists():
            schema_data = {
                "schema_version": SCHEMA_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "format": "OKF-Markdown-Card-v0.1",
            }
            self._write_file_safely(self.schema_file, json.dumps(schema_data, indent=2))
            newly_created = True

        if not self.index_file.exists():
            self.rebuild_index([])
            newly_created = True

        return newly_created

    def acquire_lock(self, holder: str = "agent") -> None:
        """Acquire an atomic write lock file. Fails closed if already held."""
        try:
            fd = os.open(str(self.lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            payload = json.dumps({
                "holder": holder,
                "pid": os.getpid(),
                "acquired_at": datetime.now(timezone.utc).isoformat(),
            })
            os.write(fd, payload.encode("utf-8"))
            os.close(fd)
        except FileExistsError:
            raise ConcurrentWriterLockError(
                f"Write lock active: another process holds lock at {self.lock_file}"
            )

    def release_lock(self, force: bool = False) -> None:
        """Release the write lock file if owned by current process or forced."""
        if self.lock_file.is_file():
            if not force:
                try:
                    data = json.loads(self.lock_file.read_text(encoding="utf-8"))
                    owner_pid = data.get("pid")
                    if owner_pid is not None and owner_pid != os.getpid():
                        # Do not release another live process's lock
                        try:
                            os.kill(owner_pid, 0)
                            # Owner process is alive: refuse to delete
                            return
                        except ProcessLookupError:
                            # Only a confirmed missing process establishes a stale lock.
                            pass
                        except OSError:
                            return
                except Exception:
                    pass
            try:
                self.lock_file.unlink()
            except FileNotFoundError:
                pass

    def has_uncommitted_transaction(self) -> Optional[Dict[str, Any]]:
        """Return journal data if an uncommitted transaction exists."""
        if self.journal_file.is_symlink():
            return {"status": "in_progress", "tx_id": "unsafe_journal_link"}
        if self.journal_file.exists() and not self.journal_file.is_file():
            return {"status": "in_progress", "tx_id": "invalid_journal_type"}
        if self.journal_file.is_file():
            try:
                data = json.loads(self.journal_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("status") == "in_progress":
                    return data
            except Exception:
                pass
            # Any present but unrecognized journal requires recovery, never normal writes.
            return {"status": "in_progress", "tx_id": "corrupted_journal"}
        return None

    def begin_transaction(
        self, tx_id: str, op_type: str, pre_existing_files: List[Path], new_files: List[Path]
    ) -> None:
        """Prepare transaction journal and backup pre-existing files before multi-file write."""
        if self.journal_file.exists() or self.journal_file.is_symlink():
            raise StorageInconsistentError("Existing transaction journal must be recovered before a new transaction.")
        for path in [self.backup_dir, *pre_existing_files, *new_files]:
            self._reject_symlink_path(Path(path))
        self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Validate every destination before copying any backup.
        for p in pre_existing_files:
            if p.is_file():
                target = self.backup_dir / p.name
                self._reject_symlink_path(target)
                if target.exists():
                    raise StorageInconsistentError("Existing transaction backup requires manual review.")
        backed_up_rel_paths = []
        backup_hashes = {}

        for p in pre_existing_files:
            if p.is_file():
                backup_target = self.backup_dir / p.name
                self._reject_symlink_path(backup_target)
                # Never follow or overwrite a pre-existing backup entry.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                source_fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                digest = hashlib.sha256()
                with os.fdopen(source_fd, "rb") as source:
                    fd = os.open(backup_target, flags, 0o600)
                    with os.fdopen(fd, "wb") as destination:
                        while chunk := source.read(1024 * 1024):
                            destination.write(chunk)
                            digest.update(chunk)
                        destination.flush()
                        os.fsync(destination.fileno())
                relative = p.relative_to(self.root_dir).as_posix()
                backed_up_rel_paths.append(relative)
                backup_hashes[relative] = digest.hexdigest()
        if backed_up_rel_paths and os.name == "posix":
            directory_fd = os.open(self.backup_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

        new_rel_paths = [p.relative_to(self.root_dir).as_posix() for p in new_files]

        journal_data = {
            "tx_id": tx_id,
            "op_type": op_type,
            "status": "in_progress",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pre_existing_files": backed_up_rel_paths,
            "backup_sha256": backup_hashes,
            "new_files": new_rel_paths,
        }
        self._write_file_safely(self.journal_file, json.dumps(journal_data, indent=2))

    def commit_transaction(self) -> None:
        """Complete transaction and remove recovery journal and backups."""
        if self.journal_file.is_file():
            self.journal_file.unlink()
        if self.backup_dir.is_dir():
            shutil.rmtree(self.backup_dir, ignore_errors=True)

    def rollback_transaction(self) -> Dict[str, Any]:
        """Roll back interrupted transaction to restore consistent state."""
        if self.journal_file.is_symlink():
            raise StorageInconsistentError("Symlinked recovery journal requires manual review.")
        if self.journal_file.exists() and not self.journal_file.is_file():
            raise StorageInconsistentError("Invalid recovery journal type requires manual review.")
        if not self.journal_file.is_file():
            return {"rolled_back": False, "reason": "No active transaction journal found."}

        try:
            journal = json.loads(self.journal_file.read_text(encoding="utf-8"))
            if not isinstance(journal, dict):
                raise ValueError("Journal is not a dict")
        except Exception as e:
            # Corrupted journal: DO NOT delete backups! Fail closed to preserve recovery evidence
            raise StorageInconsistentError(
                f"Corrupt transaction journal found at {self.journal_file}: {e}. "
                f"Cannot determine rollback targets safely; preserving backups at {self.backup_dir} for manual inspection."
            )

        # Treat recovery metadata as untrusted. Validate every target before mutation.
        def recovery_targets(key: str) -> List[Path]:
            entries = journal.get(key, [])
            if not isinstance(entries, list):
                raise StorageInconsistentError("Invalid recovery journal path list; no changes made.")
            targets = []
            for entry in entries:
                if not isinstance(entry, str):
                    raise StorageInconsistentError("Unsafe recovery journal target; no changes made.")
                # Accept legacy Windows separators only after normalization; the
                # strict allowlist below still rejects absolute paths and traversal.
                entry = entry.replace("\\", "/")
                if not (
                    entry == "index.md"
                    or re.fullmatch(r"cards/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.md", entry)
                    or re.fullmatch(r"history/[A-Za-z0-9][A-Za-z0-9_-]{0,127}-events\.jsonl", entry)
                ):
                    raise StorageInconsistentError("Unsafe recovery journal target; no changes made.")
                target = self.root_dir / entry
                if any(part.is_symlink() for part in (target, target.parent, self.backup_dir)):
                    raise StorageInconsistentError("Symlink in recovery target; no changes made.")
                targets.append(target)
            return targets

        if "pre_existing_files" not in journal or "new_files" not in journal:
            raise StorageInconsistentError("Incomplete recovery journal; no changes made.")
        pre_existing_targets = recovery_targets("pre_existing_files")
        new_targets = recovery_targets("new_files")
        if any((self.backup_dir / target.name).is_symlink() for target in pre_existing_targets):
            raise StorageInconsistentError("Symlink in recovery backup; no changes made.")
        if any(not (self.backup_dir / target.name).is_file() for target in pre_existing_targets):
            raise StorageInconsistentError("Recovery backup missing; no changes made.")
        expected_hashes = journal.get("backup_sha256")
        if not isinstance(expected_hashes, dict):
            raise StorageInconsistentError("Recovery backup hashes unavailable; manual review required.")
        for target in pre_existing_targets:
            relative = target.relative_to(self.root_dir).as_posix()
            expected = expected_hashes.get(relative)
            if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise StorageInconsistentError("Recovery backup hash missing; no changes made.")
            backup = self.backup_dir / target.name
            fd = os.open(backup, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            digest = hashlib.sha256()
            with os.fdopen(fd, "rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise StorageInconsistentError("Recovery backup hash mismatch; no changes made.")

        # Restore pre-existing files
        for target_path in pre_existing_targets:
            backup_path = self.backup_dir / target_path.name
            if backup_path.is_file():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_path, target_path)

        # Remove newly created files that were part of aborted transaction
        for target_path in new_targets:
            if target_path.is_file():
                target_path.unlink()

        # Clean up backup directory and journal
        if self.backup_dir.is_dir():
            shutil.rmtree(self.backup_dir, ignore_errors=True)
        if self.journal_file.is_file():
            self.journal_file.unlink()

        # Also rebuild index from restored files
        self.rebuild_index()

        return {"rolled_back": True, "tx_id": journal.get("tx_id")}

    def _reject_symlink_path(self, path: Path) -> None:
        try:
            relative = path.relative_to(self.root_dir)
        except ValueError as exc:
            raise StorageInconsistentError("Storage target lies outside the store.") from exc
        if ".." in relative.parts:
            raise StorageInconsistentError("Storage target contains a parent traversal.")
        current = self.root_dir
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise StorageInconsistentError("Symlinked storage target requires manual review.")

    @staticmethod
    def _read_text_no_follow(path: Path) -> str:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            return stream.read()

    @staticmethod
    def _validate_card_id(card_id: str) -> None:
        if not isinstance(card_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", card_id):
            raise ValueError("Invalid card ID; use letters, digits, underscores or hyphens.")

    def card_path(self, card_id: str) -> Path:
        self._validate_card_id(card_id)
        path = self.cards_dir / f"{card_id}.md"
        self._reject_symlink_path(path)
        return path

    def history_path(self, card_id: str) -> Path:
        self._validate_card_id(card_id)
        path = self.history_dir / f"{card_id}-events.jsonl"
        self._reject_symlink_path(path)
        return path

    def card_exists(self, card_id: str) -> bool:
        return self.card_path(card_id).is_file()

    def read_card(self, card_id: str, check_pending: bool = True) -> MemoryCard:
        if check_pending and self.has_uncommitted_transaction():
            pending = self.has_uncommitted_transaction()
            raise StorageInconsistentError(
                f"Cannot read card {card_id}: Storage has an interrupted transaction {pending.get('tx_id')}. State is unrecovered."
            )
        path = self.card_path(card_id)
        if not path.is_file():
            raise FileNotFoundError(f"Card {card_id} not found in {self.cards_dir}")
        text = self._read_text_no_follow(path)
        return MemoryCard.parse_markdown(text)

    def scan_cards(
        self, check_pending: bool = True
    ) -> Tuple[List[MemoryCard], List[Tuple[Path, Exception]]]:
        """Scan all card files in cards directory.
        
        Returns a tuple of:
        - valid_cards: List of successfully parsed MemoryCard instances
        - unreadable_files: List of (path, exception) tuples for cards that failed to read or parse
        """
        if check_pending and self.has_uncommitted_transaction():
            pending = self.has_uncommitted_transaction()
            raise StorageInconsistentError(
                f"Cannot read cards: Storage has an interrupted transaction {pending.get('tx_id')}. State is unrecovered."
            )
        self._reject_symlink_path(self.cards_dir)
        if not self.cards_dir.is_dir():
            return [], []

        valid_cards = []
        unreadable_files = []
        for path in sorted(self.cards_dir.glob("*.md")):
            try:
                self._reject_symlink_path(path)
                content = self._read_text_no_follow(path)
                card = MemoryCard.parse_markdown(content)
                valid_cards.append(card)
            except Exception as e:
                unreadable_files.append((path, e))

        return valid_cards, unreadable_files

    def list_all_cards(
        self, check_pending: bool = True, raise_on_corrupt: bool = True
    ) -> List[MemoryCard]:
        """List all valid cards.
        
        By default (raise_on_corrupt=True), fails closed with StorageInconsistentError
        if any card file is corrupt or unreadable, preventing silent retrieval omissions.
        When raise_on_corrupt=False, returns only valid readable cards without raising.
        """
        valid_cards, unreadable_files = self.scan_cards(check_pending=check_pending)
        if unreadable_files and raise_on_corrupt:
            first_path, first_err = unreadable_files[0]
            raise StorageInconsistentError(
                f"Corrupted or unreadable card file '{first_path.name}': {first_err}. "
                f"Failing closed on list/search to prevent silent retrieval omissions (found {len(unreadable_files)} unreadable card(s)). "
                f"Run check_integrity() for diagnostic report."
            )
        return valid_cards

    def write_card(self, card: MemoryCard) -> None:
        path = self.card_path(card.id)
        rendered = card.render_markdown()
        self._write_file_safely(path, rendered)

    def append_history(self, event: HistoryEvent) -> None:
        path = self.history_path(event.card_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        event_line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(event_line)

    def read_history(self, card_id: str) -> List[HistoryEvent]:
        path = self.history_path(card_id)
        if not path.is_file():
            return []
        events = []
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    events.append(HistoryEvent.from_dict(json.loads(line)))
        return events

    def rebuild_index(self, cards: Optional[List[MemoryCard]] = None) -> None:
        """Rebuild index.md from authoritative card files."""
        if cards is None:
            cards = self.list_all_cards(check_pending=False)

        now = datetime.now(timezone.utc).isoformat()
        lines = [
            "# OKF Shared Memory Index",
            "",
            f"**Schema Version:** {SCHEMA_VERSION} | **Updated:** {now}",
            "",
            "## Summary of Tracked Knowledge Cards",
            "",
            "| ID | Title | Status | Revision | Tags | Updated | Supersedes | Superseded By |",
            "|---|---|---|---|---|---|---|---|",
        ]

        # Sort: active first, then by ID
        sorted_cards = sorted(cards, key=lambda c: (0 if c.status == CardStatus.ACTIVE else 1, c.id))

        for c in sorted_cards:
            tags_str = ", ".join(c.tags)
            supersedes = c.supersedes or "-"
            superseded_by = c.superseded_by or "-"
            lines.append(
                f"| [`{c.id}`](cards/{c.id}.md) | {c.title} | `{c.status.value}` | r{c.revision} | {tags_str} | {c.updated_at[:10]} | {supersedes} | {superseded_by} |"
            )

        lines.extend([
            "",
            "## Card Summaries",
            "",
        ])

        for c in sorted_cards:
            status_indicator = "🟢 [ACTIVE]" if c.status == CardStatus.ACTIVE else f"⚪ [{c.status.value.upper()}]"
            lines.append(f"### `{c.id}`: {c.title} {status_indicator}")
            lines.append(f"- **Summary:** {c.summary}")
            if c.decision:
                lines.append(f"- **Decision:** {c.decision}")
            if c.supersedes:
                lines.append(f"- **Replaces:** `{c.supersedes}`")
            if c.superseded_by:
                lines.append(f"- **Replaced By:** `{c.superseded_by}`")
            lines.append(f"- **Sources ({len(c.source_refs)}):** " + (", ".join(f"`{s.ref_id}` ({s.verification_state.value})" for s in c.source_refs) or "none"))
            lines.append("")

        self._write_file_safely(self.index_file, "\n".join(lines) + "\n")

    def _write_file_safely(self, target_path: Path, content: str) -> None:
        """Write file using an atomic write pattern (temp file then replace)."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        temp_fd, temp_name = tempfile.mkstemp(dir=target_path.parent, prefix=".tmp_okf_")
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_name, target_path)
            if os.name == "posix":
                directory_fd = os.open(target_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            Path(temp_name).unlink(missing_ok=True)
