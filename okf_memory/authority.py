"""Single-Mac Drive Authority for OKF Shared Memory.

Coordinates Drive-backed memory on macOS using an advisory kernel cross-process
lock (fcntl.flock) held across the whole transaction lifecycle, paired with local
snapshots, journal-guided crash recovery, duplicate file resolution,
and detection of unauthorized out-of-band external edits on Drive.

ARCHITECTURAL DISCLOSURES & EXPLICIT BOUNDARIES:
1. Advisory Local Lock (Single Mac Only):
   The cross-process lock (fcntl.flock) is an advisory lock coordinating cooperating
   processes on THIS macOS machine sharing the EXACT same canonical local_state_dir path.
   It is NOT an OS-enforced mandatory barrier, and does NOT restrict non-cooperating
   processes or writers running on OTHER devices, remote cloud workers, or machines
   with independent local filesystems.
2. State Directory Scope Boundary:
   The fcntl.flock on .authority.lock ONLY coordinates processes that share the EXACT
   same canonical `local_state_dir` path on the local filesystem. If separate processes
   or agent instances point to different state directories, their lock files reside
   on different inodes and mutual exclusion will NOT be enforced between them.
3. SHA-256 for Corruption/Tampering Detection (Not Authentication):
   Unkeyed SHA-256 digests provide deterministic detection of partial writes, transmission
   errors, out-of-band mutations, and accidental disk corruption. They do NOT provide
   cryptographic authenticity or defense against an adversary with write access to the
   local state directory.
4. RETRACTED OVERCLAIM & REMAINING VULNERABILITY (Concurrent External Edits):
   External edits CAN be silently overwritten during concurrent writes.
   Because the GWS CLI and Google Drive v3 update API used by this implementation lack
   conditional HTTP headers (If-Match / ETag / CAS precondition checks), the
   pre-transaction validation (`detect_external_edits`) can only detect external
   modifications that took place BEFORE the local transaction begins.
   If an external actor modifies or adds a file in Google Drive *concurrently while this
   Mac is actively uploading or updating files during an open transaction window*, the
   external modification WILL BE SILENTLY OVERWRITTEN by the local update.
   True protection against concurrent cloud-side edits requires either an external
   distributed lease coordinator or a Drive client supporting conditional ETag writes
   (which GWS CLI currently does not provide).
5. Non-Mock Guard & Production State:
   SingleMacDriveAuthority enforces a strict non-mock guard, restricting execution to
   MockDriveAdapter until live production adapter and OAuth consent gates are independently validated.
6. Windows Platform Separation:
   Windows cross-process locking semantics (msvcrt.locking / LockFileEx) require
   separate qualification and are explicitly rejected in this implementation.
"""

import os
import sys
import re
import errno
if sys.platform != "win32":
    import fcntl
else:
    fcntl = None
import json
import uuid
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple, Set

from .models import (
    MemoryCard,
    CardStatus,
    PendingStatus,
    ClaimStatus,
    PendingCorrectionRecord,
    PendingDecisionClaim,
    ResolutionReceipt,
    SourceRef,
    SourceVerificationState,
    Proposal,
    UnapprovedWriteError,
    ConcurrentWriterLockError,
    StorageInconsistentError,
    DrivePreconditionNotSupportedError,
    ExternalEditDetectedError,
    DriveAuthenticationRequiredError,
)
from .drive_adapter import (
    BaseDriveAdapter,
    DriveFileInfo,
    GWSDriveAdapter,
    BoundedGWSDriveAdapter,
    MockDriveAdapter,
)


def _atomic_durable_write(target_path: Path, content: str) -> None:
    """Durably and atomically write content to target_path using a temp file, flush, fsync/F_FULLFSYNC, and os.replace."""
    target_path = Path(target_path)
    target_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".tmp-{uuid.uuid4().hex}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            if sys.platform == "darwin" and fcntl is not None and hasattr(fcntl, "F_FULLFSYNC"):
                try:
                    fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)
                except OSError:
                    os.fsync(f.fileno())
            else:
                os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
        # Fsync parent directory descriptor to guarantee directory entry durability
        try:
            dir_fd = os.open(str(target_path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _sanitize_latch_reason(reason: str) -> str:
    """Sanitize indeterminate latch reason to fixed safe categories, preventing credential or email leaks."""
    r_lower = str(reason).lower()
    if "timeout" in r_lower or "timed out" in r_lower:
        return "Transaction execution timed out. Mutation outcome on Drive is indeterminate."
    if "network" in r_lower or "connection" in r_lower:
        return "Network connectivity failure during transaction. State on Drive is indeterminate."
    if "permission" in r_lower or "403" in r_lower:
        return "Permission denied during transaction. State on Drive is indeterminate."
    if "unreadable" in r_lower or "corrupted" in r_lower:
        return "Corrupted or unreadable active transaction journal found."
    if "promotion" in r_lower:
        return "Interrupted transaction crashed midway through canonical promotion."
    if "journal" in r_lower:
        return "Active transaction journal in uncommitted status found."
    return "Transaction encountered indeterminate error during execution. State on Drive is unconfirmed."


def _canonical_json_bytes(data: Dict[str, Any]) -> bytes:
    """Serialize dictionary to canonical sorted UTF-8 bytes for deterministic hashing."""
    return json.dumps(data, indent=2, sort_keys=True).encode("utf-8")


def _compute_snapshot_digest(data: Dict[str, Any]) -> str:
    """Compute sha256 hex digest of snapshot payload excluding self-referential digest field."""
    clean = {k: v for k, v in data.items() if k != "digest"}
    return hashlib.sha256(_canonical_json_bytes(clean)).hexdigest()


class OSCrossProcessLock:
    """Advisory kernel cross-process lock using fcntl.flock on macOS.
    
    Automatically released by the kernel if the owning process crashes or terminates.
    """
    def __init__(self, lock_path: Path):
        # Platform check: explicitly separate Windows qualification
        if sys.platform == "win32" or fcntl is None:
            raise DrivePreconditionNotSupportedError(
                "Windows cross-process file locking semantics require separate qualification; "
                "only macOS fcntl.flock is supported in this implementation."
            )
        self.lock_path = Path(lock_path)
        self.fd: Optional[int] = None
        self._is_held = False
        self._lock_type: Optional[int] = None

    def acquire_exclusive(self, non_blocking: bool = True) -> None:
        """Acquire exclusive cross-process lock (LOCK_EX)."""
        if fcntl is None:
            raise DrivePreconditionNotSupportedError("fcntl is unavailable on this platform.")
        if self._is_held:
            raise StorageInconsistentError(
                "Reentrant lock acquisition not supported: lock is already held by this instance."
            )
        if self.lock_path.is_symlink():
            raise StorageInconsistentError(f"Security violation: lock path '{self.lock_path}' is a symlink.")
        self.lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.fd is None:
            open_flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                open_flags |= os.O_NOFOLLOW
            self.fd = os.open(str(self.lock_path), open_flags, 0o644)
        flags = fcntl.LOCK_EX
        if non_blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(self.fd, flags)
            self._is_held = True
            self._lock_type = fcntl.LOCK_EX
            # Record owner metadata in lockfile
            payload = json.dumps({
                "pid": os.getpid(),
                "acquired_at": datetime.now(timezone.utc).isoformat(),
                "lock_type": "EXCLUSIVE",
            })
            os.ftruncate(self.fd, 0)
            os.lseek(self.fd, 0, os.SEEK_SET)
            os.write(self.fd, payload.encode("utf-8"))
        except (BlockingIOError, OSError) as e:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None
            is_contention = isinstance(e, (BlockingIOError, PermissionError)) or getattr(e, "errno", None) in (
                errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES
            )
            if is_contention:
                raise ConcurrentWriterLockError(
                    f"Cross-process write lock already held by another process: {self.lock_path}"
                ) from e
            raise

    def acquire_shared(self, non_blocking: bool = True) -> None:
        """Acquire shared cross-process lock (LOCK_SH) for readers."""
        if fcntl is None:
            raise DrivePreconditionNotSupportedError("fcntl is unavailable on this platform.")
        if self._is_held:
            raise StorageInconsistentError(
                "Reentrant lock acquisition not supported: lock is already held by this instance."
            )
        if self.lock_path.is_symlink():
            raise StorageInconsistentError(f"Security violation: lock path '{self.lock_path}' is a symlink.")
        self.lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.fd is None:
            open_flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                open_flags |= os.O_NOFOLLOW
            self.fd = os.open(str(self.lock_path), open_flags, 0o644)
        flags = fcntl.LOCK_SH
        if non_blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(self.fd, flags)
            self._is_held = True
            self._lock_type = fcntl.LOCK_SH
        except (BlockingIOError, OSError) as e:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None
            is_contention = isinstance(e, (BlockingIOError, PermissionError)) or getattr(e, "errno", None) in (
                errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES
            )
            if is_contention:
                raise ConcurrentWriterLockError(
                    f"Cannot acquire shared read lock; exclusive write lock active on: {self.lock_path}"
                ) from e
            raise

    def release(self) -> None:
        """Release lock."""
        if self.fd is not None and self._is_held:
            try:
                if fcntl is not None:
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                self._is_held = False
                self._lock_type = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    @property
    def is_held(self) -> bool:
        return self._is_held

    def __enter__(self):
        self.acquire_exclusive(non_blocking=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class SingleMacDriveAuthority:
    """Single-Mac authority coordinating Drive-backed memory with advisory OS locking and snapshots."""
    def __init__(
        self,
        local_state_dir: Path,
        adapter: BaseDriveAdapter,
        drive_folder_name: str = "OKF-Memory",
    ):
        # Guard: allow MockDriveAdapter or BoundedGWSDriveAdapter (strictly scoped to authorized dedicated folder)
        is_mock = getattr(adapter, "is_mock", False)
        if not is_mock and hasattr(adapter, "check_connection"):
            try:
                is_mock = adapter.check_connection().is_mock
            except Exception:
                is_mock = False

        is_bounded_exp = getattr(adapter, "is_bounded_experimental", False)
        if not is_mock and not is_bounded_exp:
            raise DrivePreconditionNotSupportedError(
                "SingleMacDriveAuthority is restricted to MockDriveAdapter or BoundedGWSDriveAdapter (in dedicated test folder) "
                "until live production adapter and general OAuth consent gates are independently validated."
            )
        if is_bounded_exp:
            if not getattr(adapter, "dedicated_folder_id", None):
                raise DrivePreconditionNotSupportedError("BoundedGWSDriveAdapter requires dedicated_folder_id.")
            status = adapter.check_connection()
            if not status.is_connected:
                raise DriveAuthenticationRequiredError(
                    f"Bounded Drive adapter connection check failed: {status.diagnostic_message}"
                )
        raw_state_dir = Path(local_state_dir)
        if raw_state_dir.is_symlink():
            raise StorageInconsistentError(
                f"Security violation: local state directory '{raw_state_dir}' is a symlink."
            )
        self.local_state_dir = raw_state_dir.resolve()
        self.adapter = adapter
        self.drive_folder_name = drive_folder_name

        self.snapshots_dir = self.local_state_dir / "snapshots"
        self.snapshots_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.pending_dir = self.local_state_dir / "pending"
        self.pending_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.claims_dir = self.local_state_dir / "claims"
        self.claims_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.active_snapshot_file = self.local_state_dir / "active-snapshot.json"
        self.journal_file = self.local_state_dir / ".active-transaction-journal.json"
        self.latch_file = self.local_state_dir / ".indeterminate-state-latch.json"
        self._is_latched_indeterminate = self.latch_file.is_file()
        self.aborted_tx_file = self.local_state_dir / "aborted-transactions.json"
        self.lock_path = self.local_state_dir / ".authority.lock"
        self.pending_lock_path = self.local_state_dir / ".pending_decision.lock"

        self.lock = OSCrossProcessLock(self.lock_path)
        self.pending_lock = OSCrossProcessLock(self.pending_lock_path)
        self._max_observed_sequence: int = 0

    def _latch_indeterminate_state(self, reason: str) -> None:
        """Latch authority in an indeterminate state, strictly forbidding subsequent retries or automatic cleanup."""
        self._is_latched_indeterminate = True
        try:
            safe_reason = _sanitize_latch_reason(reason)
            latch_data = {
                "latched_at": datetime.now(timezone.utc).isoformat(),
                "reason": safe_reason,
                "journal_present": self.journal_file.is_file(),
            }
            _atomic_durable_write(self.latch_file, json.dumps(latch_data, indent=2))
        except Exception:
            pass

    @staticmethod
    def _validate_pending_id(pending_id: str) -> None:
        # IDs may originate in Drive card metadata and must never become paths.
        if not isinstance(pending_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", pending_id):
            raise StorageInconsistentError("Invalid pending correction ID; refusing filesystem access.")

    def save_pending_record(self, record: PendingCorrectionRecord) -> None:
        """Atomically persist pending correction record to local state directory."""
        if not hasattr(self, "pending_dir"):
            self.pending_dir = self.local_state_dir / "pending"
            self.pending_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_pending_id(record.pending_id)
        file_path = self.pending_dir / f"pending-{record.pending_id}.json"
        _atomic_durable_write(file_path, json.dumps(record.to_dict(), indent=2, ensure_ascii=False))

    def delete_pending_record(self, pending_id: str) -> bool:
        """Delete local pending record file if present (used for rollback on failed commit)."""
        if not hasattr(self, "pending_dir"):
            self.pending_dir = self.local_state_dir / "pending"
            self.pending_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_pending_id(pending_id)
        file_path = self.pending_dir / f"pending-{pending_id}.json"
        if file_path.is_file():
            file_path.unlink()
            return True
        return False

    def get_pending_record(self, pending_id: str) -> Optional[PendingCorrectionRecord]:
        """Read pending correction record by pending_id. Fails closed on corruption."""
        if not hasattr(self, "pending_dir"):
            self.pending_dir = self.local_state_dir / "pending"
            self.pending_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_pending_id(pending_id)
        file_path = self.pending_dir / f"pending-{pending_id}.json"
        if not file_path.is_file():
            return None
        try:
            content = file_path.read_text(encoding="utf-8")
            data = json.loads(content)
            return PendingCorrectionRecord.from_dict(data)
        except Exception as e:
            raise StorageInconsistentError(f"Corrupted pending record file '{file_path.name}': {e}") from e

    def list_pending_records(
        self,
        thread_id: Optional[str] = None,
        status: Optional[PendingStatus] = None,
    ) -> List[PendingCorrectionRecord]:
        """List all pending correction records, optionally filtered by thread_id or status."""
        if not hasattr(self, "pending_dir"):
            self.pending_dir = self.local_state_dir / "pending"
            self.pending_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        records = []
        for p in sorted(self.pending_dir.glob("pending-*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                rec = PendingCorrectionRecord.from_dict(data)
            except Exception as e:
                raise StorageInconsistentError(f"Corrupted pending record file '{p.name}': {e}") from e
            if thread_id and rec.thread_id != thread_id:
                continue
            if status and rec.status != status:
                continue
            records.append(rec)
        return records

    def save_decision_claim(self, claim: PendingDecisionClaim) -> None:
        """Atomically persist decision claim to local state directory."""
        if not hasattr(self, "claims_dir"):
            self.claims_dir = self.local_state_dir / "claims"
            self.claims_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_pending_id(claim.pending_id)
        file_path = self.claims_dir / f"claim-{claim.pending_id}.json"
        _atomic_durable_write(file_path, json.dumps(claim.to_dict(), indent=2, ensure_ascii=False))

    def get_decision_claim(self, pending_id: str) -> Optional[PendingDecisionClaim]:
        """Read decision claim for a pending_id. Fails closed on corruption."""
        if not hasattr(self, "claims_dir"):
            self.claims_dir = self.local_state_dir / "claims"
            self.claims_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_pending_id(pending_id)
        file_path = self.claims_dir / f"claim-{pending_id}.json"
        if not file_path.is_file():
            return None
        try:
            content = file_path.read_text(encoding="utf-8")
            data = json.loads(content)
            return PendingDecisionClaim.from_dict(data)
        except Exception as e:
            raise StorageInconsistentError(f"Corrupted decision claim file '{file_path.name}': {e}") from e

    def list_decision_claims(self) -> List[PendingDecisionClaim]:
        """List all decision claims."""
        if not hasattr(self, "claims_dir"):
            self.claims_dir = self.local_state_dir / "claims"
            self.claims_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        claims = []
        for p in sorted(self.claims_dir.glob("claim-*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                claims.append(PendingDecisionClaim.from_dict(data))
            except Exception as e:
                raise StorageInconsistentError(f"Corrupted claim file '{p.name}': {e}") from e
        return claims

    def _get_known_committed_tx_ids(self) -> Set[str]:
        """Return the set of transaction IDs verified along the active snapshot chain.

        Strictly rejects orphan or unlinked snapshots on disk.
        Fails closed with StorageInconsistentError if the active snapshot chain is invalid or corrupted.
        """
        chain = self.get_verified_active_snapshot_chain()
        tx_ids = set()
        for snap in chain:
            tid = snap.get("tx_id")
            if tid and isinstance(tid, str):
                tx_ids.add(tid)
        return tx_ids

    def _get_known_aborted_tx_ids(self) -> Set[str]:
        if not self.aborted_tx_file.is_file():
            return set()
        try:
            data = json.loads(self.aborted_tx_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return set(data)
            if isinstance(data, dict):
                return set(data.keys())
        except Exception:
            pass
        return set()

    def _record_aborted_tx(self, tx_id: str) -> None:
        known = self._get_known_aborted_tx_ids()
        known.add(tx_id)
        _atomic_durable_write(self.aborted_tx_file, json.dumps(sorted(list(known)), indent=2))

    # --- SNAPSHOT MANAGEMENT ---

    def get_active_snapshot(self) -> Optional[Dict[str, Any]]:
        """Retrieve and verify the active snapshot and pointer against accidental corruption/tampering."""
        if not self.active_snapshot_file.is_file():
            return None
        try:
            meta = json.loads(self.active_snapshot_file.read_text(encoding="utf-8"))
        except Exception as e:
            raise StorageInconsistentError(f"Corrupted active snapshot pointer metadata: {e}")

        if not isinstance(meta, dict):
            raise StorageInconsistentError("Active snapshot pointer must be a JSON dictionary.")

        filename = meta.get("snapshot_filename")
        expected_seq = meta.get("sequence")
        pointer_digest = meta.get("digest")

        if not filename or not isinstance(filename, str):
            raise StorageInconsistentError("Active snapshot pointer missing or invalid 'snapshot_filename'.")
        if expected_seq is None or not isinstance(expected_seq, int):
            raise StorageInconsistentError("Active snapshot pointer missing integer 'sequence'.")
        if not pointer_digest or not isinstance(pointer_digest, str) or not pointer_digest.startswith("sha256:"):
            raise StorageInconsistentError("Active snapshot pointer missing valid 'sha256:' digest.")

        # Pointer digest is MANDATORY to prevent forgery by stripping the field
        if "pointer_digest" not in meta or not isinstance(meta["pointer_digest"], str):
            raise StorageInconsistentError("Active snapshot pointer missing mandatory 'pointer_digest'.")

        clean_meta = {k: v for k, v in meta.items() if k != "pointer_digest"}
        expected_p_digest = f"sha256:{hashlib.sha256(_canonical_json_bytes(clean_meta)).hexdigest()}"
        if meta["pointer_digest"] != expected_p_digest:
            raise StorageInconsistentError(
                f"Active snapshot pointer digest tampering detected: expected {meta['pointer_digest']}, recomputed {expected_p_digest}."
            )

        # Monotonicity & rollback check
        if expected_seq < self._max_observed_sequence:
            raise StorageInconsistentError(
                f"Snapshot rollback detected: pointer sequence {expected_seq} is less than previously verified sequence {self._max_observed_sequence}."
            )

        # Verify filename format matches sequence and digest prefix
        raw_hex = pointer_digest.split(":", 1)[1]
        expected_filename_prefix = f"snapshot-{expected_seq:04d}-{raw_hex[:12]}"
        if not filename.startswith(expected_filename_prefix):
            raise StorageInconsistentError(
                f"Active snapshot pointer filename '{filename}' mismatches expected prefix '{expected_filename_prefix}'."
            )

        snapshot_path = self.snapshots_dir / filename
        if not snapshot_path.is_file():
            raise StorageInconsistentError(f"Active snapshot file '{filename}' missing from disk.")

        try:
            snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except Exception as e:
            raise StorageInconsistentError(f"Corrupted snapshot JSON in '{filename}': {e}")

        if not isinstance(snap_data, dict):
            raise StorageInconsistentError(f"Snapshot data in '{filename}' must be a JSON dictionary.")

        # Verify snapshot sequence matches pointer
        if snap_data.get("sequence") != expected_seq:
            raise StorageInconsistentError(
                f"Snapshot sequence mismatch: pointer has {expected_seq}, snapshot has {snap_data.get('sequence')}."
            )

        # Verify snapshot embedded digest matches pointer digest
        if snap_data.get("digest") != pointer_digest:
            raise StorageInconsistentError(
                f"Snapshot digest mismatch: pointer has {pointer_digest}, snapshot embedded has {snap_data.get('digest')}."
            )

        # Recompute snapshot content digest
        recomputed_raw = _compute_snapshot_digest(snap_data)
        recomputed_digest = f"sha256:{recomputed_raw}"
        if snap_data.get("digest") != recomputed_digest:
            raise StorageInconsistentError(
                f"Snapshot corruption verification failed: payload tampered or corrupted. "
                f"Recorded: {snap_data.get('digest')}, Recomputed: {recomputed_digest}."
            )

        # Verify parent_digest chain if sequence > 1
        if expected_seq > 1:
            parent_digest = snap_data.get("parent_digest")
            if not parent_digest or not isinstance(parent_digest, str) or not parent_digest.startswith("sha256:"):
                raise StorageInconsistentError(
                    f"Snapshot {expected_seq} missing valid parent_digest linking to prior sequence."
                )
            # Find parent snapshot by sequence AND digest prefix to prevent orphan collision
            parent_hex = parent_digest.split(":", 1)[1]
            parent_matches = list(self.snapshots_dir.glob(f"snapshot-{expected_seq-1:04d}-{parent_hex[:12]}*.json"))
            if not parent_matches:
                raise StorageInconsistentError(
                    f"Parent snapshot for sequence {expected_seq-1} with digest prefix {parent_hex[:12]} missing from snapshots directory."
                )
            if len(parent_matches) > 1:
                raise StorageInconsistentError(
                    f"Ambiguous parent snapshots matching sequence {expected_seq-1} and prefix {parent_hex[:12]}."
                )
            parent_path = parent_matches[0]
            try:
                parent_data = json.loads(parent_path.read_text(encoding="utf-8"))
            except Exception as e:
                raise StorageInconsistentError(f"Corrupted parent snapshot {parent_path.name}: {e}")
            parent_recomputed = f"sha256:{_compute_snapshot_digest(parent_data)}"
            if parent_recomputed != parent_digest or parent_data.get("digest") != parent_digest:
                raise StorageInconsistentError(
                    f"Snapshot parent_digest mismatch: snapshot {expected_seq} records {parent_digest}, "
                    f"but sequence {expected_seq-1} recomputed is {parent_recomputed}, embedded is {parent_data.get('digest')}."
                )

        self._max_observed_sequence = max(self._max_observed_sequence, expected_seq)
        return snap_data

    def get_verified_active_snapshot_chain(self) -> List[Dict[str, Any]]:
        """Traverse and strictly verify the immutable snapshot chain from active head back to sequence 1.

        Fails closed with StorageInconsistentError on:
        - Active snapshot pointer missing or invalid pointer_digest/digest/sequence.
        - Any missing, corrupted, or tampered snapshot in the chain.
        - Any ambiguous or broken parent linkages.
        Orphan snapshots not in the verified active chain are strictly ignored.
        """
        head = self.get_active_snapshot()
        if head is None:
            return []

        chain = [head]
        curr = head
        while curr.get("sequence", 1) > 1:
            seq = curr["sequence"]
            parent_digest = curr.get("parent_digest")
            if not parent_digest or not isinstance(parent_digest, str) or not parent_digest.startswith("sha256:"):
                raise StorageInconsistentError(f"Snapshot sequence {seq} missing or invalid parent_digest.")

            parent_hex = parent_digest.split(":", 1)[1]
            parent_matches = list(self.snapshots_dir.glob(f"snapshot-{seq-1:04d}-{parent_hex[:12]}*.json"))
            if not parent_matches:
                raise StorageInconsistentError(f"Parent snapshot for sequence {seq-1} missing from snapshots directory.")
            if len(parent_matches) > 1:
                raise StorageInconsistentError(f"Ambiguous parent snapshots matching sequence {seq-1} and prefix {parent_hex[:12]}.")

            parent_path = parent_matches[0]
            try:
                parent_data = json.loads(parent_path.read_text(encoding="utf-8"))
            except Exception as e:
                raise StorageInconsistentError(f"Corrupted parent snapshot {parent_path.name}: {e}")

            if not isinstance(parent_data, dict):
                raise StorageInconsistentError(f"Parent snapshot {parent_path.name} must be a JSON dictionary.")
            if parent_data.get("sequence") != seq - 1:
                raise StorageInconsistentError(
                    f"Parent snapshot {parent_path.name} sequence mismatch: expected {seq-1}, got {parent_data.get('sequence')}."
                )

            recomputed = f"sha256:{_compute_snapshot_digest(parent_data)}"
            if recomputed != parent_digest or parent_data.get("digest") != parent_digest:
                raise StorageInconsistentError(
                    f"Parent snapshot {parent_path.name} digest verification failed: recorded {parent_data.get('digest')}, recomputed {recomputed}, expected {parent_digest}."
                )

            chain.append(parent_data)
            curr = parent_data

        return chain

    def create_immutable_snapshot(
        self,
        sequence: int,
        cards: Dict[str, Any],
        drive_files: Dict[str, Any],
        event_logs: Optional[Dict[str, Any]] = None,
        parent_digest: Optional[str] = None,
        tx_id: Optional[str] = None,
        history_revisions: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create and atomically write an immutable snapshot and pointer."""
        snapshot_data = {
            "schema_version": "OKF-SNAPSHOT-v0.1",
            "sequence": sequence,
            "parent_digest": parent_digest,
            "tx_id": tx_id,
            "committed_at": datetime.now(timezone.utc).isoformat(),
            "cards": cards,
            "drive_files": drive_files,
            "event_logs": event_logs or {},
            "history_revisions": history_revisions or {},
        }
        raw_digest = _compute_snapshot_digest(snapshot_data)
        digest = f"sha256:{raw_digest}"
        snapshot_data["digest"] = digest

        filename = f"snapshot-{sequence:04d}-{raw_digest[:12]}.json"
        snapshot_path = self.snapshots_dir / filename
        if snapshot_path.exists():
            raise StorageInconsistentError(f"Snapshot file '{filename}' already exists; cannot overwrite immutable record.")

        _atomic_durable_write(snapshot_path, json.dumps(snapshot_data, indent=2))
        try:
            os.chmod(snapshot_path, 0o400)
        except OSError:
            pass

        # Update active pointer with pointer digest and snapshot digest
        pointer_payload = {
            "schema_version": "OKF-POINTER-v0.1",
            "sequence": sequence,
            "digest": digest,
            "snapshot_filename": filename,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        clean_pointer = {k: v for k, v in pointer_payload.items() if k != "pointer_digest"}
        p_raw = hashlib.sha256(_canonical_json_bytes(clean_pointer)).hexdigest()
        pointer_data = dict(pointer_payload)
        pointer_data["pointer_digest"] = f"sha256:{p_raw}"

        _atomic_durable_write(self.active_snapshot_file, json.dumps(pointer_data, indent=2))
        self._max_observed_sequence = max(self._max_observed_sequence, sequence)
        return snapshot_data

    # --- DRIVE DUPLICATE RESOLUTION ---

    def resolve_drive_file(
        self, parent_id: str, filename: str, expected_file_id: Optional[str] = None
    ) -> Optional[DriveFileInfo]:
        """Resolve Drive file by name.
        
        Strictly verifies expected_file_id if provided.
        When expected_file_id is provided, multiple files or file_id mismatch raises ExternalEditDetectedError.
        When expected_file_id is None (e.g. unindexed file check or retry resolution):
        - If all files share identical content, returns the primary match.
        - If files have divergent content, raises StorageInconsistentError.
        """
        all_files = self.adapter.list_files(parent_id=parent_id)
        files = [f for f in all_files if f.name == filename]
        if not files:
            return None
        if expected_file_id:
            if len(files) > 1:
                raise ExternalEditDetectedError(
                    f"Duplicate files detected on Drive for '{filename}' ({len(files)} files found: {[f.file_id for f in files]}). "
                    f"Failing closed to prevent foreign file takeover."
                )
            target = files[0]
            if target.file_id != expected_file_id:
                raise ExternalEditDetectedError(
                    f"File ID mismatch for '{filename}': expected {expected_file_id}, found {target.file_id}."
                )
            return target

        if len(files) == 1:
            return files[0]

        # Multi-file duplicate on Drive with no expected_file_id: compute hashes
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
            f"Divergent duplicate files detected for '{filename}': {len(files)} files found "
            f"with divergent hashes {list(unique_hashes)}. Failing closed."
        )

    def _verify_promotion_target(
        self,
        root_folder_id: str,
        filename: str,
        expected_file_id: Optional[str],
        expected_sha256: Optional[str],
    ) -> Tuple[Optional[DriveFileInfo], Optional[str]]:
        """Freshly re-list Drive and confirm a canonical target still matches the active snapshot.

        With no expected_file_id the name must be absent, so a same-name file created or
        reparented into the folder by another writer is never adopted. Otherwise exactly one
        file with that ID and hash must exist. Returns the file and its verified content.

        This narrows the race window before the following mutation but cannot close it:
        the Drive update path used here has no conditional (compare-and-swap) write.
        """
        matches = [f for f in self.adapter.list_files(parent_id=root_folder_id) if f.name == filename]
        if expected_file_id is None:
            if matches:
                raise ExternalEditDetectedError(
                    f"Concurrent external write detected: '{filename}' appeared on Drive during the transaction "
                    f"({[m.file_id for m in matches]}); refusing to adopt or overwrite it."
                )
            return None, None
        if len(matches) != 1 or matches[0].file_id != expected_file_id:
            raise ExternalEditDetectedError(
                f"Concurrent external change detected for '{filename}': expected only file {expected_file_id}, "
                f"found {[m.file_id for m in matches]}."
            )
        content = self.adapter.get_file_content(expected_file_id)
        actual = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if not expected_sha256 or actual != expected_sha256:
            raise ExternalEditDetectedError(
                f"Concurrent external modification detected on '{filename}' during the transaction: "
                f"expected sha256:{expected_sha256}, found sha256:{actual}."
            )
        return matches[0], content

    def _verify_promoted_state(self, root_folder_id: str, written: Dict[str, Tuple[str, str]]) -> None:
        """Confirm every canonical file written by this transaction is still the only file of its name
        and still holds the observed bytes, before the local snapshot is advanced.

        Detects duplicates or overwrites that land after a promotion readback. A write that lands
        between the last check and a Drive mutation can still be lost without detection.
        """
        all_files = self.adapter.list_files(parent_id=root_folder_id)
        problems = []
        for filename, (file_id, sha256) in written.items():
            matches = [f for f in all_files if f.name == filename]
            if len(matches) != 1 or matches[0].file_id != file_id:
                problems.append(f"'{filename}': expected only file {file_id}, found {[m.file_id for m in matches]}")
                continue
            actual = hashlib.sha256(self.adapter.get_file_content(file_id).encode("utf-8")).hexdigest()
            if actual != sha256:
                problems.append(f"'{filename}': expected sha256:{sha256}, found sha256:{actual}")
        if problems:
            raise ExternalEditDetectedError(
                f"Post-promotion verification failed; snapshot not advanced ({len(problems)} problems): {problems}."
            )

    # --- EXTERNAL EDIT DETECTION ---

    def detect_external_edits(self, root_folder_id: str) -> Dict[str, Any]:
        """Compare current Drive folder files against active snapshot.
        
        Raises ExternalEditDetectedError if unauthorized out-of-band modifications, additions,
        duplicate files, foreign file_ids, or delete-and-recreate collisions exist.
        """
        snapshot = self.get_active_snapshot()
        all_drive_files = self.adapter.list_files(parent_id=root_folder_id)

        if snapshot is None:
            # Storage not yet initialized under authority: check if unexpected canonical cards exist
            canonical_files = [
                f for f in all_drive_files
                if not f.name.startswith("staged-") and not f.name.startswith("committed-")
                and not f.name.startswith("aborted-") and not f.name.startswith("journal-")
            ]
            if canonical_files:
                names = [f.name for f in canonical_files]
                raise ExternalEditDetectedError(
                    f"External unmapped files detected on Drive before authority initialization: {names}. "
                    "Failing closed to prevent accidental overwrite of existing records."
                )
            return {"clean": True, "external_edits_detected": False, "discrepancies": []}

        discrepancies = []
        cleanup_deficits = []
        expected_cards = snapshot.get("cards", {})
        expected_drive_files = snapshot.get("drive_files", {})
        expected_event_logs = snapshot.get("event_logs", {})

        # Group Drive files by name to detect duplicate file name collisions
        files_by_name: Dict[str, List[DriveFileInfo]] = {}
        for f in all_drive_files:
            files_by_name.setdefault(f.name, []).append(f)

        # 1. Verify all expected cards exist, their file_ids match, and their content matches snapshot
        for card_id, card_entry in expected_cards.items():
            fname = card_entry.get("filename", f"{card_id}.md")
            if fname not in files_by_name:
                discrepancies.append(f"Expected card file '{fname}' missing from Drive folder.")
            else:
                matches = files_by_name[fname]
                exp_file_id = card_entry.get("file_id")

                # Strictly reject duplicate files sharing the same name
                if len(matches) > 1:
                    discrepancies.append(
                        f"Duplicate files detected on Drive for '{fname}' ({len(matches)} files: {[m.file_id for m in matches]})."
                    )

                # Verify file_id matches exactly
                if exp_file_id:
                    for m in matches:
                        if m.file_id != exp_file_id:
                            discrepancies.append(
                                f"Foreign or duplicate file_id detected for '{fname}': found {m.file_id}, expected {exp_file_id}."
                            )

                # Check content hash across all matches
                for mf in matches:
                    c_raw = self.adapter.get_file_content(mf.file_id)
                    actual_hash = hashlib.sha256(c_raw.encode("utf-8")).hexdigest()
                    expected_hash = card_entry.get("sha256")
                    if not expected_hash:
                        discrepancies.append(f"Card entry for '{card_id}' missing expected sha256 in snapshot.")
                    elif actual_hash != expected_hash:
                        discrepancies.append(
                            f"External unauthorized modification detected on '{fname}' (file {mf.file_id}): "
                            f"expected sha256:{expected_hash}, found sha256:{actual_hash}."
                        )

        # 2. Verify all expected event logs exist, file_ids match, and their content matches snapshot
        for ev_name, ev_entry in expected_event_logs.items():
            if ev_name not in files_by_name:
                discrepancies.append(f"Expected event log '{ev_name}' missing from Drive folder.")
            else:
                ev_matches = files_by_name[ev_name]
                exp_ev_id = ev_entry.get("file_id")

                if len(ev_matches) > 1:
                    discrepancies.append(
                        f"Duplicate event logs detected on Drive for '{ev_name}' ({len(ev_matches)} files: {[m.file_id for m in ev_matches]})."
                    )

                if exp_ev_id:
                    for m in ev_matches:
                        if m.file_id != exp_ev_id:
                            discrepancies.append(
                                f"Foreign event log file_id detected on '{ev_name}': found {m.file_id}, expected {exp_ev_id}."
                            )

                for ev_f in ev_matches:
                    ev_content = self.adapter.get_file_content(ev_f.file_id)
                    actual_ev_hash = hashlib.sha256(ev_content.encode("utf-8")).hexdigest()
                    expected_ev_hash = ev_entry.get("sha256")
                    if actual_ev_hash != expected_ev_hash:
                        discrepancies.append(
                            f"External modification detected on event log '{ev_name}' (file {ev_f.file_id}): "
                            f"expected sha256:{expected_ev_hash}, found sha256:{actual_ev_hash}."
                        )

        # 3. Verify history revision archive files
        expected_history = snapshot.get("history_revisions", {})
        for hist_name, hist_entry in expected_history.items():
            if hist_name not in files_by_name:
                discrepancies.append(f"Expected history archive file '{hist_name}' missing from Drive folder.")
            else:
                h_matches = files_by_name[hist_name]
                if len(h_matches) > 1:
                    discrepancies.append(
                        f"Duplicate history archive files detected on Drive for '{hist_name}' ({len(h_matches)} files: {[m.file_id for m in h_matches]})."
                    )
                exp_h_id = hist_entry.get("file_id")
                if exp_h_id:
                    for hm in h_matches:
                        if hm.file_id != exp_h_id:
                            discrepancies.append(
                                f"Foreign history archive file_id detected on '{hist_name}': found {hm.file_id}, expected {exp_h_id}."
                            )
                for hm in h_matches:
                    h_raw = self.adapter.get_file_content(hm.file_id)
                    actual_h_hash = hashlib.sha256(h_raw.encode("utf-8")).hexdigest()
                    expected_h_hash = hist_entry.get("sha256")
                    if actual_h_hash != expected_h_hash:
                        discrepancies.append(
                            f"External modification detected on history archive '{hist_name}' (file {hm.file_id}): "
                            f"expected sha256:{expected_h_hash}, found sha256:{actual_h_hash}."
                        )

        # 4. Check for unexpected files in Drive
        known_card_names = {c.get("filename", f"{cid}.md") for cid, c in expected_cards.items()}
        known_ev_names = set(expected_event_logs.keys())
        known_hist_names = set(expected_history.keys())
        known_names = known_card_names | known_ev_names | known_hist_names

        committed_marker_re = re.compile(r"^committed-tx-(tx-[0-9a-f]{8})\.json$")
        aborted_marker_re = re.compile(r"^aborted-tx-(tx-[0-9a-f]{8})\.json$")
        staged_tx_re = re.compile(r"^staged-tx-(tx-[0-9a-f]{8})\.json$")
        staged_file_re = re.compile(r"^staged-(tx-[0-9a-f]{8})-(.+)$")

        active_local_tx_id = None
        if self.journal_file.is_file():
            try:
                j_data = json.loads(self.journal_file.read_text(encoding="utf-8"))
                active_local_tx_id = j_data.get("tx_id")
            except Exception:
                pass

        valid_committed_tx_ids = self._get_known_committed_tx_ids()
        valid_aborted_tx_ids = self._get_known_aborted_tx_ids()

        for f in all_drive_files:
            # Transaction markers: verify strict naming, known tx_id, and payload integrity
            if f.name.startswith("committed-tx-"):
                m_c = committed_marker_re.match(f.name)
                if not m_c:
                    discrepancies.append(f"Unauthorized external file '{f.name}' has invalid commit marker naming format.")
                    continue
                tx_id = m_c.group(1)
                if tx_id not in valid_committed_tx_ids and (not active_local_tx_id or tx_id != active_local_tx_id):
                    discrepancies.append(
                        f"Unauthorized forged commit marker '{f.name}' detected on Drive (tx_id '{tx_id}' not found in snapshot history)."
                    )
                    continue
                try:
                    m_content = self.adapter.get_file_content(f.file_id)
                    m_data = json.loads(m_content)
                    if m_data.get("status") != "COMMITTED" or m_data.get("tx_id") != tx_id:
                        discrepancies.append(f"Corrupted or forged commit marker '{f.name}' content on Drive.")
                except Exception as e:
                    discrepancies.append(f"Unreadable commit marker '{f.name}' on Drive: {e}")
                continue

            if f.name.startswith("aborted-tx-"):
                m_a = aborted_marker_re.match(f.name)
                if not m_a:
                    discrepancies.append(f"Unauthorized external file '{f.name}' has invalid abort marker naming format.")
                    continue
                tx_id = m_a.group(1)
                if tx_id not in valid_aborted_tx_ids and (not active_local_tx_id or tx_id != active_local_tx_id):
                    discrepancies.append(
                        f"Unauthorized forged abort marker '{f.name}' detected on Drive (tx_id '{tx_id}' not recorded locally)."
                    )
                    continue
                try:
                    m_content = self.adapter.get_file_content(f.file_id)
                    m_data = json.loads(m_content)
                    if m_data.get("status") != "ABORTED" or m_data.get("tx_id") != tx_id:
                        discrepancies.append(f"Corrupted or forged abort marker '{f.name}' content on Drive.")
                except Exception as e:
                    discrepancies.append(f"Unreadable abort marker '{f.name}' on Drive: {e}")
                continue

            # Staged transaction files: ONLY permitted if an active local journal is running for this exact tx_id
            if f.name.startswith("staged-"):
                m_st_tx = staged_tx_re.match(f.name)
                m_st_f = staged_file_re.match(f.name)
                staged_tx = m_st_tx.group(1) if m_st_tx else (m_st_f.group(1) if m_st_f else None)
                if staged_tx is None:
                    discrepancies.append(f"Unauthorized external staged file '{f.name}' has invalid staging naming format.")
                    continue
                if not active_local_tx_id or staged_tx != active_local_tx_id:
                    if staged_tx in valid_committed_tx_ids:
                        # Known uncleaned staged file from an earlier successfully committed transaction.
                        # Accurately classify as an incomplete cleanup deficit rather than an external edit attack.
                        cleanup_deficits.append(
                            f"Incomplete cleanup deficit: leftover staged file '{f.name}' from committed transaction '{staged_tx}' detected on Drive."
                        )
                    else:
                        discrepancies.append(f"Unmanaged staged file '{f.name}' detected on Drive without active local journal.")
                    continue
                continue

            if f.name.startswith("journal-"):
                discrepancies.append(f"Unexpected journal file '{f.name}' found on Drive.")
                continue

            if f.name.startswith("history-"):
                m_hist = re.match(r"^history-(okf-[0-9a-zA-Z_-]+)-r([0-9]+)-([0-9a-fA-F]{8,64})\.md$", f.name)
                if not m_hist:
                    discrepancies.append(f"Unauthorized external file '{f.name}' has invalid history archive naming format.")
                    continue
                if f.name in expected_history:
                    # Verified in Step 3 above
                    continue
                # Unindexed history archive on Drive
                cid = m_hist.group(1)
                rev = int(m_hist.group(2))
                h_hash = m_hist.group(3).lower()

                # Permitted if active local journal promoted this file
                if active_local_tx_id and j_data and f.name in j_data.get("promoted_files", []):
                    continue

                # Or if it is an exact matching pre-image archive of an active card at current revision (retry of interrupted supersede)
                if cid in expected_cards:
                    card_entry = expected_cards[cid]
                    card_rev = card_entry.get("revision", 1)
                    card_hash = card_entry.get("sha256", "").lower()
                    if rev == card_rev and (h_hash == card_hash or card_hash.startswith(h_hash)):
                        # Verify the actual content on Drive matches
                        try:
                            act_content = self.adapter.get_file_content(f.file_id)
                            act_h = hashlib.sha256(act_content.encode("utf-8")).hexdigest()
                            if act_h == card_hash or card_hash.startswith(act_h):
                                # Matching pre-image archive from interrupted or retried supersede attempt
                                continue
                            else:
                                discrepancies.append(
                                    f"Conflicting history archive '{f.name}' detected on Drive: content hash does not match active card."
                                )
                                continue
                        except Exception as e:
                            discrepancies.append(f"Unreadable history archive '{f.name}' on Drive: {e}")
                            continue
                discrepancies.append(f"Unauthorized external history archive '{f.name}' detected in Drive.")
                continue

            if f.name not in known_names:
                if f.name.endswith(".md"):
                    discrepancies.append(f"Unauthorized external card file '{f.name}' detected in Drive.")
                else:
                    discrepancies.append(f"Unauthorized external file '{f.name}' detected in Drive.")

        if discrepancies:
            raise ExternalEditDetectedError(
                f"Unauthorized external out-of-band edits detected on Drive ({len(discrepancies)} discrepancies): "
                f"{discrepancies}. Failing closed."
            )

        return {
            "clean": len(cleanup_deficits) == 0,
            "external_edits_detected": False,
            "cleanup_deficits_detected": len(cleanup_deficits) > 0,
            "discrepancies": [],
            "cleanup_deficits": cleanup_deficits,
        }

    # --- TRANSACTION EXECUTION UNDER OS LOCK ---

    def execute_transaction(
        self,
        proposal: Proposal,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Execute complete write transaction holding advisory cross-process lock for the entire duration."""
        # 0. Mutation restriction: reject any adapter that is not the exact concrete MockDriveAdapter type
        # BEFORE any root creation, recovery, network, or storage mutation.
        # Subclasses and duck-typed objects are strictly rejected to prevent overriding methods for network writes.
        if type(self.adapter) is not MockDriveAdapter:
            raise DrivePreconditionNotSupportedError(
                f"SingleMacDriveAuthority write mutations are strictly restricted to the exact concrete "
                f"in-memory MockDriveAdapter type. Adapter '{type(self.adapter).__name__}' "
                f"(exact type: {type(self.adapter)}) is rejected for mutations before any root creation, "
                "recovery, network, or storage mutation until a separately designed authorization/data boundary is verified."
            )
        return self._execute_transaction_under_lock(proposal, actor)

    def _execute_transaction_under_lock(
        self,
        proposal: Proposal,
        actor: str = "antigravity",
    ) -> Dict[str, Any]:
        """Internal transaction execution under exclusive local OS flock."""
        # 0. Eliminate internal bypass: guard applies directly within this method
        if type(self) is SingleMacDriveAuthority:
            if type(self.adapter) is not MockDriveAdapter:
                raise DrivePreconditionNotSupportedError(
                    f"SingleMacDriveAuthority write mutations are strictly restricted to the exact concrete "
                    f"in-memory MockDriveAdapter type. Adapter '{type(self.adapter).__name__}' "
                    f"(exact type: {type(self.adapter)}) is rejected for mutations before any root creation, "
                    "recovery, network, or storage mutation until a separately designed authorization/data boundary is verified."
                )

        # 0b. Enforce indeterminate state latch: fail closed on prior uncertain create or crash
        if self._is_latched_indeterminate or self.latch_file.is_file():
            raise StorageInconsistentError(
                "Authority is latched in an INDETERMINATE state due to a prior unconfirmed or "
                "interrupted transaction. Automatic retries and cleanup are strictly forbidden. "
                "Manual inspection and recovery required before any further operations."
            )

        # 1. Acquire advisory cross-process lock for the entire transaction
        self.lock.acquire_exclusive(non_blocking=True)
        try:
            # Another cooperating writer may have latched an uncertain result
            # after our initial check and before this lock was acquired.
            if self._is_latched_indeterminate or self.latch_file.exists() or self.latch_file.is_symlink():
                raise StorageInconsistentError("Authority is latched in an indeterminate state; transaction refused.")
            root_folder = self.adapter.get_or_create_root_folder(self.drive_folder_name)

            # 2. Crash recovery check: verify no uncommitted journal exists from prior crashed process
            if self.journal_file.is_file():
                self._recover_interrupted_journal(root_folder.file_id)

            # 3. Detect unauthorized out-of-band edits on Drive
            self.detect_external_edits(root_folder.file_id)

            # 4. Enforce proposal approval and digest integrity
            if not proposal.is_approved or not proposal.is_verified_approval():
                raise UnapprovedWriteError(
                    f"Transaction rejected: Proposal {proposal.proposal_id} lacks verified approval."
                )

            approval_classification = proposal.get_approval_classification()
            if approval_classification not in ("simulated_test_approval", "routine_ai_managed"):
                raise UnapprovedWriteError(
                    f"Transaction rejected: Proposal {proposal.proposal_id} has approval classification "
                    f"'{approval_classification}'. Self-declared human approval or unkeyed claims are strictly "
                    "prohibited from executing writes. Supported classifications are 'simulated_test_approval' "
                    "for simulated tests and 'routine_ai_managed' for routine AI secretary memory management."
                )

            if approval_classification == "simulated_test_approval":
                if (
                    not proposal.approval_record
                    or type(proposal.approval_record.is_simulated) is not bool
                    or not proposal.approval_record.is_simulated
                ):
                    raise UnapprovedWriteError(
                        f"Transaction rejected: Proposal {proposal.proposal_id} approval record must have strict boolean is_simulated=True."
                    )
            elif approval_classification == "routine_ai_managed":
                if (
                    not proposal.approval_record
                    or type(proposal.approval_record.is_simulated) is not bool
                    or proposal.approval_record.is_simulated is not False
                ):
                    raise UnapprovedWriteError(
                        f"Transaction rejected: Proposal {proposal.proposal_id} routine_ai_managed record must have strict boolean is_simulated=False."
                    )

            card = proposal.proposed_card
            tx_id = f"tx-{uuid.uuid4().hex[:8]}"

            # Active snapshot
            active_snap = self.get_active_snapshot()
            current_seq = active_snap.get("sequence", 0) if active_snap else 0
            current_cards = dict(active_snap.get("cards", {})) if active_snap else {}
            current_drive_files = dict(active_snap.get("drive_files", {})) if active_snap else {}

            # Strict action_type and target validation
            if proposal.action_type == "create":
                if proposal.target_card_id is not None:
                    raise StorageInconsistentError(
                        f"Create proposal cannot specify target_card_id: got '{proposal.target_card_id}'."
                    )
                if card.supersedes is not None:
                    raise StorageInconsistentError(
                        f"Create proposal card cannot have supersedes link: got '{card.supersedes}'."
                    )
                if card.status not in (CardStatus.ACTIVE, CardStatus.PENDING_RESOLUTION):
                    raise StorageInconsistentError(
                        f"Create proposal card must have status 'active' or 'pending_resolution', got '{card.status}'."
                    )
                if card.revision != 1:
                    raise StorageInconsistentError(
                        f"Create proposal card must have revision 1, got {card.revision}."
                    )
                if card.superseded_by is not None:
                    raise StorageInconsistentError(
                        f"Create proposal card cannot have superseded_by set."
                    )
                # Prevent create from silently overwriting existing card
                if card.id in current_cards:
                    raise StorageInconsistentError(
                        f"Cannot create card '{card.id}': card already exists in snapshot."
                    )
                existing_drive_card = self.resolve_drive_file(root_folder.file_id, f"{card.id}.md")
                if existing_drive_card is not None:
                    raise StorageInconsistentError(
                        f"Cannot create card '{card.id}': card file '{card.id}.md' already exists on Drive."
                    )

            elif proposal.action_type == "supersede":
                if not proposal.target_card_id:
                    raise StorageInconsistentError("Supersede proposal must specify target_card_id.")
                if card.supersedes != proposal.target_card_id:
                    raise StorageInconsistentError(
                        f"Supersede target mismatch: proposal specifies '{proposal.target_card_id}' "
                        f"but card supersedes '{card.supersedes}'."
                    )
                if card.id == card.supersedes:
                    raise StorageInconsistentError(
                        f"Self-supersede invalid: card '{card.id}' cannot supersede itself."
                    )
                if card.status != CardStatus.ACTIVE:
                    raise StorageInconsistentError(
                        f"Successor card must have status 'active', got '{card.status}'."
                    )
                if card.superseded_by is not None:
                    raise StorageInconsistentError("Successor card cannot have superseded_by set.")
                if card.id in current_cards:
                    raise StorageInconsistentError(
                        f"Cannot supersede with existing card id '{card.id}': card already in snapshot."
                    )
                existing_drive_succ = self.resolve_drive_file(root_folder.file_id, f"{card.id}.md")
                if existing_drive_succ is not None:
                    raise StorageInconsistentError(
                        f"Cannot supersede with existing card id '{card.id}': file already exists on Drive."
                    )
                if proposal.expected_revision is None:
                    raise StorageInconsistentError("Supersede proposal must specify expected_revision.")
            else:
                raise StorageInconsistentError(f"Unsupported proposal action_type: '{proposal.action_type}'.")

            # Predecessor validation if supersede
            pred_card = None
            if card.supersedes:
                if card.supersedes not in current_cards:
                    raise StorageInconsistentError(
                        f"Predecessor card '{card.supersedes}' not found in active snapshot."
                    )
                pred_entry = current_cards[card.supersedes]
                if pred_entry.get("status") == CardStatus.SUPERSEDED.value:
                    raise StorageInconsistentError(
                        f"Predecessor card '{card.supersedes}' is already superseded."
                    )
                if pred_entry.get("revision") != proposal.expected_revision:
                    raise StorageInconsistentError(
                        f"Revision conflict on predecessor '{card.supersedes}': expected {proposal.expected_revision}, "
                        f"found {pred_entry.get('revision')}."
                    )
                # Fetch actual predecessor card from Drive to update
                pred_f = self.resolve_drive_file(root_folder.file_id, f"{card.supersedes}.md")
                if not pred_f:
                    raise StorageInconsistentError(f"Predecessor card file '{card.supersedes}.md' missing from Drive.")
                pred_raw = self.adapter.get_file_content(pred_f.file_id)
                # Validate predecessor content hash against snapshot
                pred_hash_check = hashlib.sha256(pred_raw.encode("utf-8")).hexdigest()
                if pred_entry.get("sha256") and pred_hash_check != pred_entry["sha256"]:
                    raise ExternalEditDetectedError(
                        f"Predecessor content hash mismatch on Drive: expected sha256:{pred_entry['sha256']}, "
                        f"got sha256:{pred_hash_check}."
                    )
                pred_card = MemoryCard.parse_markdown(pred_raw)
                if pred_card.id != card.supersedes:
                    raise StorageInconsistentError(
                        f"Predecessor file '{pred_f.name}' contains mismatched card id '{pred_card.id}', expected '{card.supersedes}'."
                    )

            # Pre-requisite validation for pending card if supersede proposal specifies pending_card_id
            pending_card = None
            pending_hash_check = None
            p_raw = None
            if proposal.action_type == "supersede" and proposal.pending_card_id:
                pid = proposal.pending_card_id
                if pid not in current_cards:
                    raise StorageInconsistentError(
                        f"Pending card '{pid}' specified in proposal not found in active snapshot."
                    )
                p_entry = current_cards[pid]
                if p_entry.get("status") != CardStatus.PENDING_RESOLUTION.value:
                    raise StorageInconsistentError(
                        f"Pending card '{pid}' has invalid status '{p_entry.get('status')}' on Drive. "
                        f"Expected status '{CardStatus.PENDING_RESOLUTION.value}'."
                    )
                p_file = self.resolve_drive_file(root_folder.file_id, f"{pid}.md")
                if not p_file:
                    raise StorageInconsistentError(f"Pending card file '{pid}.md' missing from Drive.")
                p_raw = self.adapter.get_file_content(p_file.file_id)
                pending_hash_check = hashlib.sha256(p_raw.encode("utf-8")).hexdigest()
                if p_entry.get("sha256") and pending_hash_check != p_entry["sha256"]:
                    raise ExternalEditDetectedError(
                        f"Pending card content hash mismatch on Drive: expected sha256:{p_entry['sha256']}, "
                        f"got sha256:{pending_hash_check}."
                    )
                pending_card = MemoryCard.parse_markdown(p_raw)
                if pending_card.id != pid:
                    raise StorageInconsistentError(
                        f"Pending card file '{p_file.name}' contains mismatched card id '{pending_card.id}', expected '{pid}'."
                    )

            # --- STEP 5: PREPARE STAGED PAYLOADS ---
            rendered_card = card.render_markdown()
            card_hash = hashlib.sha256(rendered_card.encode("utf-8")).hexdigest()
            staged_card_name = f"staged-{tx_id}-{card.id}.md"

            approval_classification = proposal.get_approval_classification()
            is_simulated = bool(proposal.approval_record.is_simulated) if proposal.approval_record else False

            event_line = json.dumps({
                "card_id": card.id,
                "tx_id": tx_id,
                "actor": actor,
                "action": proposal.action_type,
                "digest": proposal.approved_digest,
                "revision": card.revision,
                "sha256": card_hash,
                "approval_classification": approval_classification,
                "is_simulated": is_simulated,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }) + "\n"
            event_hash = hashlib.sha256(event_line.encode("utf-8")).hexdigest()
            staged_event_name = f"staged-{tx_id}-{card.id}-events.jsonl"

            expected_files = {
                staged_card_name: card_hash,
                staged_event_name: event_hash,
            }

            staged_pred_name = None
            rendered_pred = None
            pred_hash = None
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

            staged_pending_name = None
            rendered_pending = None
            pending_hash = None
            pending_event_line = None
            staged_pending_event_name = None
            if pending_card and p_raw:
                pending_tags = list(pending_card.tags)
                res_to_tag = f"resolved_to:{card.id}"
                if res_to_tag not in pending_tags:
                    pending_tags.append(res_to_tag)
                res_target_tag = f"resolved_target:{card.supersedes}"
                if res_target_tag not in pending_tags:
                    pending_tags.append(res_target_tag)
                if "resolution_status:resolved" not in pending_tags:
                    pending_tags.append("resolution_status:resolved")
                res_actor_tag = f"resolved_by:{actor}"
                if res_actor_tag not in pending_tags:
                    pending_tags.append(res_actor_tag)
                pending_tags = sorted(list(set(pending_tags)))

                now_iso = datetime.now(timezone.utc).isoformat()
                provenance_section = (
                    f"\n\n### Resolution Status & Provenance\n"
                    f"- **Status:** Resolved\n"
                    f"- **Resolved Onto Predecessor:** {card.supersedes} (Revision {proposal.expected_revision})\n"
                    f"- **Successor Card ID:** {card.id}\n"
                    f"- **Resolved At:** {now_iso}\n"
                    f"- **Resolved By:** {actor}\n"
                    f"- **Transaction ID:** {tx_id}\n"
                    f"- **Reason / Evidence:** {proposal.reason}\n"
                )
                resolved_body = (pending_card.body_markdown or "").rstrip() + provenance_section

                updated_pending = MemoryCard(
                    id=pending_card.id,
                    title=pending_card.title,
                    summary=pending_card.summary,
                    tags=pending_tags,
                    status=CardStatus.RESOLVED,
                    decision=pending_card.decision,
                    reason=f"Resolved pending correction onto {card.supersedes} (successor {card.id}) by {actor}: {proposal.reason}",
                    source_refs=pending_card.source_refs,
                    created_at=pending_card.created_at,
                    updated_at=now_iso,
                    verified_at=None,
                    revision=pending_card.revision + 1,
                    supersedes=pending_card.supersedes,
                    superseded_by=card.id,
                    body_markdown=resolved_body,
                )
                rendered_pending = updated_pending.render_markdown()
                pending_hash = hashlib.sha256(rendered_pending.encode("utf-8")).hexdigest()
                staged_pending_name = f"staged-{tx_id}-{pending_card.id}-resolved.md"
                expected_files[staged_pending_name] = pending_hash

                pending_event_line = json.dumps({
                    "card_id": pending_card.id,
                    "tx_id": tx_id,
                    "actor": actor,
                    "action": "resolved",
                    "resolved_to": card.id,
                    "resolved_target": card.supersedes,
                    "digest": proposal.approved_digest,
                    "revision": pending_card.revision + 1,
                    "sha256": pending_hash,
                    "approval_classification": approval_classification,
                    "is_simulated": is_simulated,
                    "timestamp": now_iso,
                }) + "\n"
                pending_event_hash = hashlib.sha256(pending_event_line.encode("utf-8")).hexdigest()
                staged_pending_event_name = f"staged-{tx_id}-{pending_card.id}-events.jsonl"
                expected_files[staged_pending_event_name] = pending_event_hash

            pre_images = {}
            if pred_card:
                exp_pred_fid = current_cards.get(pred_card.id, {}).get("file_id")
                if exp_pred_fid:
                    pre_images[f"{pred_card.id}.md"] = {
                        "file_id": exp_pred_fid,
                        "content": self.adapter.get_file_content(exp_pred_fid),
                    }
                exp_pe_fid = active_snap.get("event_logs", {}).get(f"{pred_card.id}-events.jsonl", {}).get("file_id") if active_snap else None
                if exp_pe_fid:
                    pre_images[f"{pred_card.id}-events.jsonl"] = {
                        "file_id": exp_pe_fid,
                        "content": self.adapter.get_file_content(exp_pe_fid),
                    }
            if pending_card and p_raw:
                exp_pend_fid = current_cards.get(pending_card.id, {}).get("file_id")
                if exp_pend_fid:
                    pre_images[f"{pending_card.id}.md"] = {
                        "file_id": exp_pend_fid,
                        "content": p_raw,
                    }
                exp_pend_efid = active_snap.get("event_logs", {}).get(f"{pending_card.id}-events.jsonl", {}).get("file_id") if active_snap else None
                if exp_pend_efid:
                    pre_images[f"{pending_card.id}-events.jsonl"] = {
                        "file_id": exp_pend_efid,
                        "content": self.adapter.get_file_content(exp_pend_efid),
                    }

            # --- STEP 6: BEGIN WAL JOURNAL ---
            journal_data = {
                "tx_id": tx_id,
                "status": "STAGING",
                "parent_sequence": current_seq,
                "parent_digest": active_snap.get("digest") if active_snap else None,
                "card_id": card.id,
                "predecessor_id": card.supersedes,
                "pending_card_id": pending_card.id if pending_card else None,
                "expected_files": expected_files,
                "pre_images": pre_images,
                "promoted_files": [],
                "approval_classification": approval_classification,
                "is_simulated": is_simulated,
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # Upload staged intent and payload to Drive
            intent_data = {
                "tx_id": tx_id,
                "status": "STAGED",
                "action_type": proposal.action_type,
                "card_id": card.id,
                "predecessor_id": card.supersedes,
                "pending_card_id": pending_card.id if pending_card else None,
                "expected_files": expected_files,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self.adapter.create_file(f"staged-tx-{tx_id}.json", json.dumps(intent_data, indent=2), parent_id=root_folder.file_id, mime_type="application/json")
            self.adapter.create_file(staged_card_name, rendered_card, parent_id=root_folder.file_id, mime_type="text/markdown")
            self.adapter.create_file(staged_event_name, event_line, parent_id=root_folder.file_id, mime_type="application/jsonl")
            if pred_card and staged_pred_name and rendered_pred:
                self.adapter.create_file(staged_pred_name, rendered_pred, parent_id=root_folder.file_id, mime_type="text/markdown")
            if pending_card and staged_pending_name and rendered_pending and pending_event_line:
                self.adapter.create_file(staged_pending_name, rendered_pending, parent_id=root_folder.file_id, mime_type="text/markdown")
                self.adapter.create_file(staged_pending_event_name, pending_event_line, parent_id=root_folder.file_id, mime_type="application/jsonl")

            # --- STEP 7: STRICT PRE-PROMOTION DIGEST VALIDATION ---
            for fname, exp_hash in expected_files.items():
                f_match = self.resolve_drive_file(root_folder.file_id, fname)
                if not f_match:
                    raise StorageInconsistentError(f"Staged payload '{fname}' missing from Drive. Failing closed.")
                content = self.adapter.get_file_content(f_match.file_id)
                actual_h = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if actual_h != exp_hash:
                    raise StorageInconsistentError(
                        f"Pre-promotion digest mismatch on '{fname}': expected {exp_hash}, got {actual_h}."
                    )

            # --- STEP 8: CANONICAL PROMOTION WITH JOURNALING ---
            journal_data["status"] = "PROMOTING"
            _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # Every canonical target must still match the active snapshot before any canonical
            # mutation. Absent targets must remain absent: same-name files created or reparented
            # in by another writer during staging are rejected, never adopted.
            snap_event_logs = active_snap.get("event_logs", {}) if active_snap else {}

            def _snapshot_target(filename: str, entry: Optional[Dict[str, Any]]) -> Tuple[str, Optional[str], Optional[str]]:
                entry = entry or {}
                return filename, entry.get("file_id"), entry.get("sha256")

            promotion_targets = [
                _snapshot_target(f"{card.id}.md", None),
                _snapshot_target(f"{card.id}-events.jsonl", snap_event_logs.get(f"{card.id}-events.jsonl")),
            ]
            if pred_card:
                promotion_targets.append(_snapshot_target(f"{pred_card.id}.md", current_cards.get(pred_card.id)))
                promotion_targets.append(
                    _snapshot_target(f"{pred_card.id}-events.jsonl", snap_event_logs.get(f"{pred_card.id}-events.jsonl"))
                )
            if pending_card and p_raw:
                promotion_targets.append(_snapshot_target(f"{pending_card.id}.md", current_cards.get(pending_card.id)))
                promotion_targets.append(
                    _snapshot_target(f"{pending_card.id}-events.jsonl", snap_event_logs.get(f"{pending_card.id}-events.jsonl"))
                )
            targets_by_name = {t[0]: t for t in promotion_targets}
            for target in promotion_targets:
                self._verify_promotion_target(root_folder.file_id, *target)

            promoted = []
            written: Dict[str, Tuple[str, str]] = {}
            all_drive_files = self.adapter.list_files(parent_id=root_folder.file_id)

            # Pre-requisite for supersede: durably archive predecessor exact prior bytes BEFORE any mutation
            archive_f = None
            archive_filename = None
            if pred_card and rendered_pred:
                # --- PRESERVATION OF EXACT PRE-CORRECTION CARD CONTENT ---
                # Before overwriting predecessor or promoting successor, durably create and read back an immutable revision artifact
                # containing its exact prior bytes, bound by ID, revision, and hash.
                archive_filename = f"history-{pred_card.id}-r{pred_card.revision}-{pred_hash_check}.md"
                matching_archives = [f for f in all_drive_files if f.name == archive_filename]
                if len(matching_archives) > 1:
                    raise StorageInconsistentError(
                        f"Duplicate archive files detected on Drive for '{archive_filename}': "
                        f"{[f.file_id for f in matching_archives]}."
                    )
                elif len(matching_archives) == 1:
                    # Archive already exists on Drive (e.g. from prior attempt or retry)
                    archive_f = matching_archives[0]
                    existing_raw = self.adapter.get_file_content(archive_f.file_id)
                    existing_hash = hashlib.sha256(existing_raw.encode("utf-8")).hexdigest()
                    if existing_hash != pred_hash_check:
                        raise StorageInconsistentError(
                            f"Archive conflict on Drive for '{archive_filename}': "
                            f"existing file has sha256:{existing_hash}, expected sha256:{pred_hash_check}. "
                            "Silent overwrite of existing archive is strictly forbidden."
                        )
                    # Matching bytes confirmed: reuse without mutating/overwriting
                else:
                    # Create new immutable archive on Drive
                    archive_f = self.adapter.create_file(
                        archive_filename,
                        pred_raw,
                        parent_id=root_folder.file_id,
                        mime_type="text/markdown",
                    )

                # Durable readback verification of exact prior bytes and hash
                readback_raw = self.adapter.get_file_content(archive_f.file_id)
                readback_hash = hashlib.sha256(readback_raw.encode("utf-8")).hexdigest()
                if readback_hash != pred_hash_check or readback_raw != pred_raw:
                    raise StorageInconsistentError(
                        f"Predecessor archive readback verification failed for '{archive_filename}': "
                        f"expected sha256:{pred_hash_check}, observed sha256:{readback_hash}."
                    )

                promoted.append(archive_filename)
                written[archive_filename] = (archive_f.file_id, pred_hash_check)
                journal_data["promoted_files"] = list(promoted)
                _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # 1. Promote card. The new card name must still be absent; a same-name file that
            # appeared since staging is rejected rather than overwritten.
            self._verify_promotion_target(root_folder.file_id, *targets_by_name[f"{card.id}.md"])
            card_f = self.adapter.create_file(f"{card.id}.md", rendered_card, parent_id=root_folder.file_id)
            promoted.append(f"{card.id}.md")
            journal_data["promoted_files"] = list(promoted)
            _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # Read back canonical card from Drive to record observed hash
            obs_card_raw = self.adapter.get_file_content(card_f.file_id)
            obs_card_hash = hashlib.sha256(obs_card_raw.encode("utf-8")).hexdigest()
            if obs_card_hash != card_hash:
                raise StorageInconsistentError(
                    f"Promoted card readback verification failed: expected {card_hash}, observed {obs_card_hash}."
                )

            written[f"{card.id}.md"] = (card_f.file_id, obs_card_hash)

            # 2. Promote event log. Only a snapshot-recorded log is appended to; an unindexed
            # same-name log is never adopted, so foreign event lines cannot enter the history.
            existing_ev, cur_e = self._verify_promotion_target(
                root_folder.file_id, *targets_by_name[f"{card.id}-events.jsonl"]
            )
            if existing_ev:
                ev_f = self.adapter.update_file(existing_ev.file_id, cur_e + event_line)
            else:
                cur_e = ""
                ev_f = self.adapter.create_file(f"{card.id}-events.jsonl", event_line, parent_id=root_folder.file_id, mime_type="application/jsonl")
            promoted.append(f"{card.id}-events.jsonl")
            journal_data["promoted_files"] = list(promoted)
            _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            expected_ev_content = cur_e + event_line
            expected_ev_hash = hashlib.sha256(expected_ev_content.encode("utf-8")).hexdigest()
            obs_ev_raw = self.adapter.get_file_content(ev_f.file_id)
            obs_ev_hash = hashlib.sha256(obs_ev_raw.encode("utf-8")).hexdigest()
            if obs_ev_hash != expected_ev_hash:
                raise StorageInconsistentError(
                    f"Promoted event log readback verification failed: expected sha256:{expected_ev_hash}, observed sha256:{obs_ev_hash}."
                )
            written[f"{card.id}-events.jsonl"] = (ev_f.file_id, obs_ev_hash)

            # 3. Promote predecessor if supersede: only the snapshot-recorded file, unchanged since the snapshot
            obs_pred_hash = None
            obs_pe_hash = None
            pred_drive_f = None
            pe_f = None
            if pred_card and rendered_pred:
                pred_target, _ = self._verify_promotion_target(
                    root_folder.file_id, *targets_by_name[f"{pred_card.id}.md"]
                )
                pred_drive_f = self.adapter.update_file(pred_target.file_id, rendered_pred)
                promoted.append(f"{pred_card.id}.md")

                obs_pred_raw = self.adapter.get_file_content(pred_drive_f.file_id)
                obs_pred_hash = hashlib.sha256(obs_pred_raw.encode("utf-8")).hexdigest()
                if obs_pred_hash != pred_hash:
                    raise StorageInconsistentError(
                        f"Promoted predecessor readback verification failed: expected {pred_hash}, observed {obs_pred_hash}."
                    )

                pred_event_line = json.dumps({
                    "card_id": pred_card.id,
                    "tx_id": tx_id,
                    "actor": actor,
                    "action": "superseded",
                    "superseded_by": card.id,
                    "revision": pred_card.revision + 1,
                    "sha256": obs_pred_hash,
                    "digest": proposal.approved_digest,
                    "approval_classification": approval_classification,
                    "is_simulated": is_simulated,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }) + "\n"
                existing_pe, cur_pe = self._verify_promotion_target(
                    root_folder.file_id, *targets_by_name[f"{pred_card.id}-events.jsonl"]
                )
                if existing_pe:
                    pe_f = self.adapter.update_file(existing_pe.file_id, cur_pe + pred_event_line)
                else:
                    cur_pe = ""
                    pe_f = self.adapter.create_file(f"{pred_card.id}-events.jsonl", pred_event_line, parent_id=root_folder.file_id, mime_type="application/jsonl")
                promoted.append(f"{pred_card.id}-events.jsonl")

                expected_pe_content = cur_pe + pred_event_line
                expected_pe_hash = hashlib.sha256(expected_pe_content.encode("utf-8")).hexdigest()
                obs_pe_raw = self.adapter.get_file_content(pe_f.file_id)
                obs_pe_hash = hashlib.sha256(obs_pe_raw.encode("utf-8")).hexdigest()
                if obs_pe_hash != expected_pe_hash:
                    raise StorageInconsistentError(
                        f"Promoted predecessor event log readback verification failed: expected sha256:{expected_pe_hash}, observed sha256:{obs_pe_hash}."
                    )
                written[f"{pred_card.id}.md"] = (pred_drive_f.file_id, obs_pred_hash)
                written[f"{pred_card.id}-events.jsonl"] = (pe_f.file_id, obs_pe_hash)

                journal_data["promoted_files"] = list(promoted)
                _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # 4. Durably archive pending card prior bytes and promote resolved pending card if pending_card
            pending_archive_f = None
            pending_archive_filename = None
            obs_pending_hash = None
            obs_pe_hash_pending = None
            pending_drive_f = None
            pending_ev_f = None
            if pending_card and rendered_pending and p_raw:
                pending_archive_filename = f"history-{pending_card.id}-r{pending_card.revision}-{pending_hash_check}.md"
                matching_p_archives = [f for f in all_drive_files if f.name == pending_archive_filename]
                if len(matching_p_archives) > 1:
                    raise StorageInconsistentError(
                        f"Duplicate archive files detected on Drive for '{pending_archive_filename}': "
                        f"{[f.file_id for f in matching_p_archives]}."
                    )
                elif len(matching_p_archives) == 1:
                    pending_archive_f = matching_p_archives[0]
                    existing_raw = self.adapter.get_file_content(pending_archive_f.file_id)
                    existing_hash = hashlib.sha256(existing_raw.encode("utf-8")).hexdigest()
                    if existing_hash != pending_hash_check:
                        raise StorageInconsistentError(
                            f"Archive conflict on Drive for '{pending_archive_filename}': "
                            f"existing file has sha256:{existing_hash}, expected sha256:{pending_hash_check}."
                        )
                else:
                    pending_archive_f = self.adapter.create_file(
                        pending_archive_filename,
                        p_raw,
                        parent_id=root_folder.file_id,
                        mime_type="text/markdown",
                    )

                # Readback verification
                rb_p_raw = self.adapter.get_file_content(pending_archive_f.file_id)
                rb_p_hash = hashlib.sha256(rb_p_raw.encode("utf-8")).hexdigest()
                if rb_p_hash != pending_hash_check or rb_p_raw != p_raw:
                    raise StorageInconsistentError(
                        f"Pending card archive readback verification failed for '{pending_archive_filename}': "
                        f"expected sha256:{pending_hash_check}, observed sha256:{rb_p_hash}."
                    )
                promoted.append(pending_archive_filename)
                written[pending_archive_filename] = (pending_archive_f.file_id, pending_hash_check)
                journal_data["promoted_files"] = list(promoted)
                _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

                # Promote resolved pending card: only the snapshot-recorded file, unchanged since the snapshot
                pending_target, _ = self._verify_promotion_target(
                    root_folder.file_id, *targets_by_name[f"{pending_card.id}.md"]
                )
                pending_drive_f = self.adapter.update_file(pending_target.file_id, rendered_pending)
                promoted.append(f"{pending_card.id}.md")

                obs_pending_raw = self.adapter.get_file_content(pending_drive_f.file_id)
                obs_pending_hash = hashlib.sha256(obs_pending_raw.encode("utf-8")).hexdigest()
                if obs_pending_hash != pending_hash:
                    raise StorageInconsistentError(
                        f"Promoted pending card readback verification failed: expected {pending_hash}, observed {obs_pending_hash}."
                    )

                # Promote pending event log
                existing_pend_ev, cur_pe_pend = self._verify_promotion_target(
                    root_folder.file_id, *targets_by_name[f"{pending_card.id}-events.jsonl"]
                )
                if existing_pend_ev:
                    pending_ev_f = self.adapter.update_file(existing_pend_ev.file_id, cur_pe_pend + pending_event_line)
                else:
                    cur_pe_pend = ""
                    pending_ev_f = self.adapter.create_file(f"{pending_card.id}-events.jsonl", pending_event_line, parent_id=root_folder.file_id, mime_type="application/jsonl")
                promoted.append(f"{pending_card.id}-events.jsonl")

                expected_pe_pend_content = cur_pe_pend + pending_event_line
                expected_pe_pend_hash = hashlib.sha256(expected_pe_pend_content.encode("utf-8")).hexdigest()
                obs_pe_raw_pend = self.adapter.get_file_content(pending_ev_f.file_id)
                obs_pe_hash_pending = hashlib.sha256(obs_pe_raw_pend.encode("utf-8")).hexdigest()
                if obs_pe_hash_pending != expected_pe_pend_hash:
                    raise StorageInconsistentError(
                        f"Promoted pending event log readback verification failed: expected sha256:{expected_pe_pend_hash}, observed sha256:{obs_pe_hash_pending}."
                    )
                written[f"{pending_card.id}.md"] = (pending_drive_f.file_id, obs_pending_hash)
                written[f"{pending_card.id}-events.jsonl"] = (pending_ev_f.file_id, obs_pe_hash_pending)

                journal_data["promoted_files"] = list(promoted)
                _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # Re-check all written files immediately before the snapshot is advanced, so a
            # duplicate or overwrite landing after a readback is not recorded as committed.
            self._verify_promoted_state(root_folder.file_id, written)

            # --- STEP 9: ADVANCE SNAPSHOT LOCALLY FIRST ---
            new_cards = dict(current_cards)
            new_cards[card.id] = {
                "file_id": card_f.file_id,
                "filename": f"{card.id}.md",
                "revision": card.revision,
                "status": card.status.value,
                "sha256": obs_card_hash,
                "supersedes": card.supersedes,
                "superseded_by": None,
            }
            if pred_card and pred_drive_f:
                pred_info = dict(new_cards[pred_card.id])
                pred_info["status"] = CardStatus.SUPERSEDED.value
                pred_info["revision"] = pred_card.revision + 1
                pred_info["superseded_by"] = card.id
                pred_info["sha256"] = obs_pred_hash
                new_cards[pred_card.id] = pred_info

            if pending_card and pending_drive_f:
                p_info = dict(new_cards[pending_card.id])
                p_info["status"] = CardStatus.RESOLVED.value
                p_info["revision"] = pending_card.revision + 1
                p_info["superseded_by"] = card.id
                p_info["resolved_to"] = card.id
                p_info["resolved_target"] = card.supersedes
                p_info["sha256"] = obs_pending_hash
                new_cards[pending_card.id] = p_info

            new_drive_files = dict(current_drive_files)
            new_drive_files[card_f.file_id] = {"name": f"{card.id}.md", "sha256": obs_card_hash}
            if pred_card and pred_drive_f:
                new_drive_files[pred_drive_f.file_id] = {"name": f"{pred_card.id}.md", "sha256": obs_pred_hash}
            if pending_card and pending_drive_f:
                new_drive_files[pending_drive_f.file_id] = {"name": f"{pending_card.id}.md", "sha256": obs_pending_hash}

            new_event_logs = dict(active_snap.get("event_logs", {})) if active_snap else {}
            new_event_logs[f"{card.id}-events.jsonl"] = {"file_id": ev_f.file_id, "sha256": obs_ev_hash}
            if pred_card and pe_f:
                new_event_logs[f"{pred_card.id}-events.jsonl"] = {"file_id": pe_f.file_id, "sha256": obs_pe_hash}
            if pending_card and pending_ev_f:
                new_event_logs[f"{pending_card.id}-events.jsonl"] = {"file_id": pending_ev_f.file_id, "sha256": obs_pe_hash_pending}

            new_history = dict(active_snap.get("history_revisions", {})) if active_snap else {}
            if pred_card and archive_f and archive_filename:
                new_history[archive_filename] = {
                    "file_id": archive_f.file_id,
                    "card_id": pred_card.id,
                    "revision": pred_card.revision,
                    "sha256": pred_hash_check,
                    "archived_at": datetime.now(timezone.utc).isoformat(),
                    "tx_id": tx_id,
                }
                new_drive_files[archive_f.file_id] = {"name": archive_filename, "sha256": pred_hash_check}
            if pending_card and pending_archive_f and pending_archive_filename:
                new_history[pending_archive_filename] = {
                    "file_id": pending_archive_f.file_id,
                    "card_id": pending_card.id,
                    "revision": pending_card.revision,
                    "sha256": pending_hash_check,
                    "archived_at": datetime.now(timezone.utc).isoformat(),
                    "tx_id": tx_id,
                }
                new_drive_files[pending_archive_f.file_id] = {"name": pending_archive_filename, "sha256": pending_hash_check}

            new_seq = current_seq + 1
            snap = self.create_immutable_snapshot(
                sequence=new_seq,
                cards=new_cards,
                drive_files=new_drive_files,
                event_logs=new_event_logs,
                parent_digest=active_snap.get("digest") if active_snap else None,
                tx_id=tx_id,
                history_revisions=new_history,
            )

            # Update journal status to COMMITTED
            journal_data["status"] = "COMMITTED"
            journal_data["sequence"] = new_seq
            journal_data["snapshot_digest"] = snap["digest"]
            _atomic_durable_write(self.journal_file, json.dumps(journal_data, indent=2))

            # --- STEP 10: WRITE COMMIT RECEIPT TO DRIVE ---
            receipt_data = {
                "tx_id": tx_id,
                "status": "COMMITTED",
                "card_id": card.id,
                "predecessor_id": card.supersedes,
                "approval_classification": approval_classification,
                "is_simulated": is_simulated,
                "committed_at": datetime.now(timezone.utc).isoformat(),
            }
            if pending_card and pending_archive_filename:
                receipt_data["pending_card_id"] = pending_card.id
                receipt_data["pending_archive_filename"] = pending_archive_filename
            self.adapter.create_file(f"committed-tx-{tx_id}.json", json.dumps(receipt_data, indent=2), parent_id=root_folder.file_id, mime_type="application/json")

            # Cleanup staged files on Drive
            all_drive_files_cleanup = self.adapter.list_files(parent_id=root_folder.file_id)
            staged_cleanup = [
                f for f in all_drive_files_cleanup
                if f.name.startswith(f"staged-{tx_id}-") or f.name == f"staged-tx-{tx_id}.json"
            ]
            uncleaned_staged = []
            indeterminate_cleanup_err = None
            for idx, sf in enumerate(staged_cleanup):
                if hasattr(self.adapter, "delete_file"):
                    try:
                        self.adapter.delete_file(sf.file_id)
                    except Exception as del_err:
                        indeterminate_cleanup_err = del_err
                        # Indeterminate cleanup mutation error (e.g. timeout or delete failure):
                        # STOP immediately! No additional deletes or mutations may proceed after uncertain outcome!
                        uncleaned_staged.append({
                            "name": sf.name,
                            "file_id": sf.file_id,
                            "error": type(del_err).__name__,
                            "reason": str(del_err),
                        })
                        for rem_sf in staged_cleanup[idx + 1:]:
                            uncleaned_staged.append({
                                "name": rem_sf.name,
                                "file_id": rem_sf.file_id,
                                "error": "unattempted_stopped_after_mutation_failure",
                            })
                        break

            if uncleaned_staged:
                # Track uncleaned staged files so they are preserved as evidence and not misclassified
                pending_cleanup_file = self.local_state_dir / ".pending-cleanup-staged-files.json"
                try:
                    existing_pending = []
                    if pending_cleanup_file.is_file():
                        existing_pending = json.loads(pending_cleanup_file.read_text(encoding="utf-8"))
                    existing_pending.extend(uncleaned_staged)
                    _atomic_durable_write(pending_cleanup_file, json.dumps(existing_pending, indent=2))
                except Exception:
                    pass
                self._latch_indeterminate_state(
                    f"Transaction {tx_id} committed, but staged file cleanup encountered indeterminate mutation failure: "
                    f"{type(indeterminate_cleanup_err).__name__}. Further mutations stopped."
                )

            # Cleanup journal
            if self.journal_file.is_file():
                self.journal_file.unlink()

            ret = {
                "success": True,
                "tx_id": tx_id,
                "sequence": new_seq,
                "snapshot_digest": snap["digest"],
                "card_id": card.id,
                "promoted_files": promoted,
                "history_filename": archive_filename if (pred_card and archive_filename) else None,
                "history_archive_hash": pred_hash_check if (pred_card and archive_filename) else None,
                "cleanup_complete": len(uncleaned_staged) == 0,
                "uncleaned_staged_files": [f["name"] for f in uncleaned_staged],
                "cleanup_error": str(indeterminate_cleanup_err) if indeterminate_cleanup_err else None,
            }
            if pending_card and pending_archive_filename:
                ret["pending_card_id"] = pending_card.id
                ret["pending_archive_filename"] = pending_archive_filename
                ret["pending_archive_hash"] = pending_hash_check
            return ret
        except Exception as exc:
            if self.journal_file.is_file():
                self._latch_indeterminate_state(
                    f"Transaction encountered error during execution: {type(exc).__name__}: {exc}. State on Drive is indeterminate."
                )
            raise
        finally:
            self.lock.release()

    def _recover_interrupted_journal(self, root_folder_id: str) -> None:
        """Handle journal left behind by a crashed or interrupted process."""
        try:
            journal_data = json.loads(self.journal_file.read_text(encoding="utf-8"))
        except Exception:
            self._latch_indeterminate_state("Unreadable active transaction journal found.")
            raise StorageInconsistentError("Storage corrupted: unreadable active transaction journal found.")

        if not isinstance(journal_data, dict):
            self._latch_indeterminate_state("Journal is not a JSON dictionary.")
            raise StorageInconsistentError("Storage corrupted: journal must be a JSON dictionary.")

        tx_id = journal_data.get("tx_id")
        status = journal_data.get("status")
        promoted = journal_data.get("promoted_files", [])

        # Check if active snapshot committed this tx_id before crash
        active_snap = self.get_active_snapshot()
        if active_snap and active_snap.get("tx_id") == tx_id:
            # Transaction fully committed and snapshot advanced before crashing;
            # Roll forward Drive receipt if missing, clean up staged files, and delete journal
            all_files = self.adapter.list_files(parent_id=root_folder_id)
            receipt_name = f"committed-tx-{tx_id}.json"
            if not any(f.name == receipt_name for f in all_files):
                receipt_data = {
                    "tx_id": tx_id,
                    "status": "COMMITTED",
                    "recovered": True,
                    "card_id": journal_data.get("card_id"),
                    "predecessor_id": journal_data.get("predecessor_id"),
                    "approval_classification": journal_data.get("approval_classification", "unknown"),
                    "is_simulated": journal_data.get("is_simulated", False),
                    "committed_at": datetime.now(timezone.utc).isoformat(),
                }
                self.adapter.create_file(receipt_name, json.dumps(receipt_data, indent=2), parent_id=root_folder_id, mime_type="application/json")

            staged_files = [f for f in all_files if f.name.startswith(f"staged-{tx_id}-") or f.name == f"staged-tx-{tx_id}.json"]
            for sf in staged_files:
                if hasattr(self.adapter, "delete_file"):
                    try:
                        self.adapter.delete_file(sf.file_id)
                    except Exception:
                        pass
            if self.journal_file.is_file():
                self.journal_file.unlink()
            return

        if status == "PROMOTING" or len(promoted) > 0:
            self._latch_indeterminate_state(
                f"Interrupted transaction '{tx_id}' crashed midway through canonical promotion."
            )
            raise StorageInconsistentError(
                f"Storage corrupted: Interrupted transaction '{tx_id}' crashed midway through canonical promotion "
                f"({len(promoted)} files promoted: {promoted}). Active journal and pre-images preserved at "
                f"'{self.journal_file}' for forensic inspection. Automated recovery is disabled by default to prevent "
                "overwriting out-of-band edits or same-name files; storage fails closed."
            )

        # Any interrupted transaction that did not advance the active snapshot chain
        # leaves Drive in an indeterminate state.
        # Latch indeterminate state immediately; forbid automatic recovery, cleanup, or retries.
        self._latch_indeterminate_state(
            f"Interrupted transaction '{tx_id}' found in status '{status}'. Outcome on Drive is indeterminate."
        )
        raise StorageInconsistentError(
            f"Storage indeterminate: Interrupted transaction '{tx_id}' found in status '{status}'. "
            "Drive mutations may have partially occurred. Automatic retries and automatic cleanup "
            "are strictly forbidden to prevent data loss or silent split-brain; active journal and "
            f"pre-images preserved intact at '{self.journal_file}'. Manual inspection required."
        )

    def manual_recover_interrupted_promotion(
        self,
        root_folder_id: str,
        action: str = "rollback",
        operator: str = "manual_operator",
        notes: str = "",
    ) -> Dict[str, Any]:
        """Unconditional fail-closed stub for interrupted promotion recovery.
        
        RECOVERY IS UNIMPLEMENTED:
        Independent review demonstrated that automated recovery (rollback or rollforward)
        from interrupted canonical promotion is unsafe on Google Drive due to severe retry
        and data-loss failure modes (duplicate predecessor events, lost journals after retry failure,
        unverified pre-images, event-log tampering, parent snapshot mismatch, and races with
        external Drive writes).
        
        This method is an unconditional fail-closed stub. It performs ZERO mutating adapter
        calls (no creates, updates, deletes, or renames) under any circumstances, even when
        presented with adversarial journals or modified Drive files.
        
        Storage remains fail-closed and locked; the active journal and all pre-images/staged
        files are preserved untouched on disk and Drive for forensic investigation.
        
        Raises:
            ValueError: If action is not 'rollback' or 'rollforward'.
            StorageInconsistentError: Unconditionally raised to refuse recovery and preserve storage.
        """
        if action not in ("rollback", "rollforward"):
            raise ValueError(f"Invalid recovery action '{action}'. Must be 'rollback' or 'rollforward'.")

        self.lock.acquire_exclusive(non_blocking=True)
        try:
            if not self.journal_file.is_file():
                raise StorageInconsistentError("Recovery rejected: No active transaction journal found.")

            try:
                journal_data = json.loads(self.journal_file.read_text(encoding="utf-8"))
            except Exception as e:
                raise StorageInconsistentError(f"Recovery rejected: Unreadable transaction journal: {e}")

            if not isinstance(journal_data, dict):
                raise StorageInconsistentError("Recovery rejected: Journal must be a JSON dictionary.")

            tx_id = journal_data.get("tx_id", "unknown_tx")
            promoted_files = list(journal_data.get("promoted_files", []))

            # RECOVERY IS UNIMPLEMENTED AND UNCONDITIONALLY FAILS CLOSED:
            # Independent review invariant: automated recovery cannot be safely implemented
            # on Google Drive without atomic conditional headers or multi-file transaction semantics.
            # Zero adapter mutations or deletions are executed under any circumstances.
            # The active journal is preserved intact for forensic analysis.
            raise StorageInconsistentError(
                f"Manual recovery '{action}' for transaction '{tx_id}' refused (recovery is UNIMPLEMENTED): "
                f"Automated recovery from interrupted canonical promotion ({len(promoted_files)} files promoted: {promoted_files}) "
                "is unsafe and unimplemented due to severe retry, data-loss, and external race hazards. "
                f"Zero mutations or deletions were performed. Journal preserved intact at '{self.journal_file}' for forensic inspection."
            )
        finally:
            self.lock.release()

    def read_card_with_provenance(self, card_id: str) -> Dict[str, Any]:
        """Read card holding shared cross-process lock (LOCK_SH), validating links and disclaimers.
        
        Read-safe: does NOT create Drive folders under shared read lock.
        Validates content hash against active snapshot and fails closed on tampering.
        """
        self.lock.acquire_shared(non_blocking=True)
        try:
            root_folder = self.adapter.find_root_folder(self.drive_folder_name)
            if not root_folder:
                raise FileNotFoundError(f"Root folder '{self.drive_folder_name}' not found on Drive.")

            if self.journal_file.is_file():
                raise StorageInconsistentError("Read rejected: uncommitted transaction journal active.")

            # Integrity check on read: verify Drive folder state against active snapshot
            self.detect_external_edits(root_folder.file_id)

            snap = self.get_active_snapshot()
            if not snap or card_id not in snap.get("cards", {}):
                raise FileNotFoundError(f"Card '{card_id}' not found in active snapshot.")

            card_entry = snap["cards"][card_id]
            card_f = self.resolve_drive_file(
                root_folder.file_id, card_entry["filename"], expected_file_id=card_entry.get("file_id")
            )
            if not card_f:
                raise FileNotFoundError(f"Card file '{card_entry['filename']}' missing from Drive.")

            card_raw = self.adapter.get_file_content(card_f.file_id)
            # Verify content hash against snapshot
            actual_card_hash = hashlib.sha256(card_raw.encode("utf-8")).hexdigest()
            if card_entry.get("sha256") and actual_card_hash != card_entry["sha256"]:
                raise ExternalEditDetectedError(
                    f"Content corruption detected on '{card_entry['filename']}': expected sha256:{card_entry['sha256']}, got sha256:{actual_card_hash}."
                )

            card = MemoryCard.parse_markdown(card_raw)
            warnings = []

            # Predecessor link check
            pred_link_state = "none_recorded"
            pred_card_data = None
            if card.supersedes:
                pred_exp_id = snap.get("cards", {}).get(card.supersedes, {}).get("file_id")
                try:
                    pred_f = self.resolve_drive_file(
                        root_folder.file_id, f"{card.supersedes}.md", expected_file_id=pred_exp_id
                    )
                except ExternalEditDetectedError:
                    raise
                except Exception:
                    pred_f = None

                if not pred_f:
                    pred_link_state = "missing"
                else:
                    try:
                        p_raw = self.adapter.get_file_content(pred_f.file_id)
                        p_card = MemoryCard.parse_markdown(p_raw)
                        # If predecessor is in snapshot, verify hash
                        if card.supersedes in snap.get("cards", {}):
                            p_exp_hash = snap["cards"][card.supersedes].get("sha256")
                            p_act_hash = hashlib.sha256(p_raw.encode("utf-8")).hexdigest()
                            if p_exp_hash and p_act_hash != p_exp_hash:
                                raise ExternalEditDetectedError(
                                    f"Predecessor card '{card.supersedes}' content hash mismatch: "
                                    f"expected sha256:{p_exp_hash}, found sha256:{p_act_hash}."
                                )
                            pred_card_data = p_card.to_dict()
                            pred_link_state = "available"
                        else:
                            pred_card_data = p_card.to_dict()
                            pred_link_state = "unindexed_unverified"
                            warnings.append(
                                f"Predecessor card '{card.supersedes}' exists on Drive but is not indexed in active snapshot; link is unverified."
                            )
                    except ExternalEditDetectedError:
                        raise
                    except Exception:
                        pred_link_state = "unreadable"

            # Successor link check
            succ_link_state = "none_recorded"
            succ_card_data = None
            if card.superseded_by:
                succ_exp_id = snap.get("cards", {}).get(card.superseded_by, {}).get("file_id")
                try:
                    succ_f = self.resolve_drive_file(
                        root_folder.file_id, f"{card.superseded_by}.md", expected_file_id=succ_exp_id
                    )
                except ExternalEditDetectedError:
                    raise
                except Exception:
                    succ_f = None

                if not succ_f:
                    succ_link_state = "missing"
                else:
                    try:
                        s_raw = self.adapter.get_file_content(succ_f.file_id)
                        s_card = MemoryCard.parse_markdown(s_raw)
                        if card.superseded_by in snap.get("cards", {}):
                            s_exp_hash = snap["cards"][card.superseded_by].get("sha256")
                            s_act_hash = hashlib.sha256(s_raw.encode("utf-8")).hexdigest()
                            if s_exp_hash and s_act_hash != s_exp_hash:
                                raise ExternalEditDetectedError(
                                    f"Successor card '{card.superseded_by}' content hash mismatch: "
                                    f"expected sha256:{s_exp_hash}, found sha256:{s_act_hash}."
                                )
                            succ_card_data = s_card.to_dict()
                            succ_link_state = "available"
                        else:
                            succ_card_data = s_card.to_dict()
                            succ_link_state = "unindexed_unverified"
                            warnings.append(
                                f"Successor card '{card.superseded_by}' exists on Drive but is not indexed in active snapshot; link is unverified."
                            )
                    except ExternalEditDetectedError:
                        raise
                    except Exception:
                        succ_link_state = "unreadable"

            if pred_link_state in ("missing", "unreadable"):
                warnings.append(f"Predecessor link '{card.supersedes}' is {pred_link_state}.")
            if succ_link_state in ("missing", "unreadable"):
                warnings.append(f"Successor link '{card.superseded_by}' is {succ_link_state}.")

            # Source provenance warnings and verification summary
            source_warnings, source_summary = self._evaluate_card_sources(card)
            warnings.extend(source_warnings)

            # Approval provenance evaluation from hash-covered event history
            appr_warnings, appr_summary = self._evaluate_card_approval_provenance(card, snap, root_folder.file_id)
            warnings.extend(appr_warnings)

            return {
                "card": card.to_dict(),
                "status": card.status.value,
                "snapshot_sequence": snap.get("sequence"),
                "snapshot_digest": snap.get("digest"),
                "predecessor_link_state": pred_link_state,
                "predecessor_card": pred_card_data,
                "successor_link_state": succ_link_state,
                "successor_card": succ_card_data,
                "unknown_successor_disclaimer": "Absence of unknown successors cannot be proven. An out-of-band update or unindexed revision may exist.",
                "warnings": warnings,
                "source_verification": source_summary,
                "approval_provenance": appr_summary,
                "is_presented_as_verified": source_summary["is_verified"],
                "is_verified_authorization": False,
            }
        finally:
            self.lock.release()

    def read_card_history(self, card_id: str) -> Dict[str, Any]:
        """Read full traceable history of a memory card, including exact pre-correction archived revisions on Drive.
        
        Under shared OS lock:
        - Verifies Drive folder integrity and active snapshot.
        - Parses all past revisions recorded in event logs.
        - Fetches immutable revision artifacts (history-<card_id>-r<rev>-<hash>.md) for prior revisions.
        - Surfaces explicit states: 'HASH_MATCHED_ARCHIVE', 'CURRENT_HEAD', 'UNAVAILABLE', 'CORRUPTED', 'CONFLICT_OR_DUPLICATE'.
        - Never fabricates prior history.
        - Traces correction chains (supersedes and superseded_by links).
        """
        self.lock.acquire_shared(non_blocking=True)
        try:
            root_folder = self.adapter.find_root_folder(self.drive_folder_name)
            if not root_folder:
                raise FileNotFoundError(f"Root folder '{self.drive_folder_name}' not found on Drive.")

            if self.journal_file.is_file():
                raise StorageInconsistentError("Read rejected: uncommitted transaction journal active.")

            # Integrity check on read: verify Drive folder state against active snapshot
            self.detect_external_edits(root_folder.file_id)

            snap = self.get_active_snapshot()
            if not snap or card_id not in snap.get("cards", {}):
                raise FileNotFoundError(f"Card '{card_id}' not found in active snapshot.")

            card_entry = snap["cards"][card_id]
            card_f = self.resolve_drive_file(
                root_folder.file_id, card_entry["filename"], expected_file_id=card_entry.get("file_id")
            )
            if not card_f:
                raise FileNotFoundError(f"Card file '{card_entry['filename']}' missing from Drive.")

            card_raw = self.adapter.get_file_content(card_f.file_id)
            actual_card_hash = hashlib.sha256(card_raw.encode("utf-8")).hexdigest()
            if card_entry.get("sha256") and actual_card_hash != card_entry["sha256"]:
                raise ExternalEditDetectedError(
                    f"Content corruption detected on '{card_entry['filename']}': expected sha256:{card_entry['sha256']}, got sha256:{actual_card_hash}."
                )

            current_card = MemoryCard.parse_markdown(card_raw)

            # Read event log for this card
            events_by_rev: Dict[int, Dict[str, Any]] = {}
            ev_entry = snap.get("event_logs", {}).get(f"{card_id}-events.jsonl")
            if ev_entry:
                ev_f = self.resolve_drive_file(
                    root_folder.file_id, f"{card_id}-events.jsonl", expected_file_id=ev_entry.get("file_id")
                )
                if ev_f:
                    ev_raw = self.adapter.get_file_content(ev_f.file_id)
                    for line in ev_raw.splitlines():
                        if line.strip():
                            try:
                                ev_data = json.loads(line)
                                rev_num = ev_data.get("revision")
                                if rev_num is not None:
                                    events_by_rev[int(rev_num)] = ev_data
                            except Exception:
                                pass

            # Gather all history files for this card on Drive
            all_drive_files = self.adapter.list_files(parent_id=root_folder.file_id)
            hist_re = re.compile(r"^history-" + re.escape(card_id) + r"-r([0-9]+)-([0-9a-fA-F]{8,64})\.md$")
            hist_files_by_rev: Dict[int, List[DriveFileInfo]] = {}
            for f in all_drive_files:
                m_h = hist_re.match(f.name)
                if m_h:
                    r_int = int(m_h.group(1))
                    hist_files_by_rev.setdefault(r_int, []).append(f)

            # Build revision history entries from min_rev to max_rev
            all_revs = [current_card.revision] + list(events_by_rev.keys()) + list(hist_files_by_rev.keys())
            max_rev = max(all_revs) if all_revs else 1
            min_rev = min(all_revs) if all_revs else 1

            if max_rev > 10000 or (max_rev - min_rev) > 500:
                raise StorageInconsistentError(
                    f"Excessive revision span {max_rev - min_rev} for card '{card_id}'; "
                    "refusing to iterate history to prevent denial of service."
                )

            revisions_history = []
            for r in range(min_rev, max_rev + 1):
                ev_data = events_by_rev.get(r, {})
                action = ev_data.get("action", "unknown")
                tx_id = ev_data.get("tx_id")
                timestamp = ev_data.get("timestamp")

                if r == current_card.revision:
                    # Current head state
                    revisions_history.append({
                        "revision": r,
                        "action": action if action != "unknown" else ("superseded" if current_card.status == CardStatus.SUPERSEDED else "active"),
                        "archive_status": "CURRENT_HEAD",
                        "status": current_card.status.value,
                        "sha256": actual_card_hash,
                        "is_hash_verified": True,
                        "exact_content": card_raw,
                        "summary": current_card.summary,
                        "decision": current_card.decision,
                        "reason": current_card.reason,
                        "tx_id": tx_id,
                        "timestamp": timestamp or current_card.updated_at,
                        "disclaimer": "Current head revision in active snapshot.",
                    })
                elif r < current_card.revision:
                    # Past pre-correction revision
                    matches = hist_files_by_rev.get(r, [])
                    if len(matches) == 0:
                        revisions_history.append({
                            "revision": r,
                            "action": action,
                            "archive_status": "UNAVAILABLE",
                            "status": "historical_unarchived",
                            "sha256": ev_data.get("sha256"),
                            "is_hash_verified": False,
                            "exact_content": None,
                            "summary": None,
                            "decision": None,
                            "reason": f"Exact prior content artifact for revision {r} is unavailable on Google Drive.",
                            "tx_id": tx_id,
                            "timestamp": timestamp,
                            "disclaimer": "Historical revision content is unavailable. History is not fabricated.",
                        })
                    elif len(matches) > 1:
                        revisions_history.append({
                            "revision": r,
                            "action": action,
                            "archive_status": "CONFLICT_OR_DUPLICATE",
                            "status": "historical_ambiguous",
                            "sha256": ev_data.get("sha256"),
                            "is_hash_verified": False,
                            "exact_content": None,
                            "summary": None,
                            "decision": None,
                            "reason": f"Multiple archive files found on Drive for revision {r}: {[f.name for f in matches]}.",
                            "tx_id": tx_id,
                            "timestamp": timestamp,
                            "disclaimer": "Duplicate archive conflict. Content cannot be verified safely.",
                        })
                    else:
                        af = matches[0]
                        try:
                            a_raw = self.adapter.get_file_content(af.file_id)
                            a_hash = hashlib.sha256(a_raw.encode("utf-8")).hexdigest()
                            m_fn = hist_re.match(af.name)
                            fn_hash = m_fn.group(2).lower() if m_fn else ""
                            exp_hash = (ev_data.get("sha256") or fn_hash).lower()

                            is_prefix_only = len(fn_hash) < 64 or (ev_data.get("sha256") and len(ev_data.get("sha256")) < 64)
                            if is_prefix_only:
                                revisions_history.append({
                                    "revision": r,
                                    "action": action,
                                    "archive_status": "UNVERIFIED_PREFIX_ONLY",
                                    "status": "historical_unverified_prefix",
                                    "archive_filename": af.name,
                                    "archive_file_id": af.file_id,
                                    "sha256": a_hash,
                                    "expected_sha256": exp_hash,
                                    "is_hash_verified": False,
                                    "exact_content": a_raw,
                                    "reason": f"Filename or event log contains truncated hash ({len(fn_hash)} chars). Full 64-char SHA-256 required for verification.",
                                    "tx_id": tx_id,
                                    "timestamp": timestamp,
                                    "disclaimer": "Truncated hash prefix observed. Prefix match is not full content integrity verification.",
                                })
                            elif exp_hash and a_hash != exp_hash:
                                revisions_history.append({
                                    "revision": r,
                                    "action": action,
                                    "archive_status": "CORRUPTED",
                                    "status": "historical_corrupted",
                                    "archive_filename": af.name,
                                    "archive_file_id": af.file_id,
                                    "sha256": a_hash,
                                    "expected_sha256": exp_hash,
                                    "is_hash_verified": False,
                                    "exact_content": None,
                                    "summary": None,
                                    "decision": None,
                                    "reason": f"Content hash mismatch on '{af.name}': expected {exp_hash}, observed {a_hash}.",
                                    "tx_id": tx_id,
                                    "timestamp": timestamp,
                                    "disclaimer": "Archived revision corrupted on Drive.",
                                })
                            else:
                                try:
                                    past_card = MemoryCard.parse_markdown(a_raw)
                                    if past_card.id != card_id or past_card.revision != r:
                                        mismatch_reason = (
                                            f"Embedded archive metadata mismatch in '{af.name}': "
                                            f"card_id '{past_card.id}' vs expected '{card_id}', "
                                            f"revision {past_card.revision} vs expected {r}."
                                        )
                                        revisions_history.append({
                                            "revision": r,
                                            "action": action,
                                            "archive_status": "CORRUPTED",
                                            "status": "historical_corrupted",
                                            "archive_filename": af.name,
                                            "archive_file_id": af.file_id,
                                            "sha256": a_hash,
                                            "is_hash_verified": False,
                                            "exact_content": None,
                                            "reason": mismatch_reason,
                                            "tx_id": tx_id,
                                            "timestamp": timestamp,
                                            "disclaimer": "Archive card embedded ID or revision does not match filename or expected revision.",
                                        })
                                    else:
                                        revisions_history.append({
                                            "revision": r,
                                            "action": action,
                                            "archive_status": "HASH_MATCHED_ARCHIVE",
                                            "status": past_card.status.value,
                                            "archive_filename": af.name,
                                            "archive_file_id": af.file_id,
                                            "sha256": a_hash,
                                            "is_hash_verified": True,
                                            "exact_content": a_raw,
                                            "summary": past_card.summary,
                                            "decision": past_card.decision,
                                            "reason": past_card.reason,
                                            "source_refs": [s.to_dict() for s in past_card.source_refs],
                                            "tx_id": tx_id,
                                            "timestamp": timestamp,
                                            "disclaimer": (
                                                "Archive content matches unkeyed filename hash; external modification remains possible. "
                                                "SHA-256 is an integrity observation, not authentication or guaranteed immutability."
                                            ),
                                        })
                                except Exception as parse_err:
                                    revisions_history.append({
                                        "revision": r,
                                        "action": action,
                                        "archive_status": "CORRUPTED",
                                        "status": "historical_corrupted",
                                        "archive_filename": af.name,
                                        "archive_file_id": af.file_id,
                                        "sha256": a_hash,
                                        "is_hash_verified": False,
                                        "exact_content": None,
                                        "reason": f"Archive card markdown parse failure: {parse_err}",
                                        "tx_id": tx_id,
                                        "timestamp": timestamp,
                                    })
                        except Exception as read_err:
                            revisions_history.append({
                                "revision": r,
                                "action": action,
                                "archive_status": "UNAVAILABLE",
                                "status": "historical_unreadable",
                                "reason": f"Unreadable archive file '{af.name}': {read_err}",
                                "tx_id": tx_id,
                                "timestamp": timestamp,
                            })

            # Trace correction links (predecessors and successors)
            supersedes_chain = []
            curr_pred = current_card.supersedes
            visited_pred = {card_id}
            while curr_pred and curr_pred in snap.get("cards", {}):
                if curr_pred in visited_pred:
                    raise StorageInconsistentError("Cycle detected in predecessor history links.")
                visited_pred.add(curr_pred)
                supersedes_chain.append(curr_pred)
                p_entry = snap["cards"][curr_pred]
                p_f = self.resolve_drive_file(root_folder.file_id, p_entry["filename"], expected_file_id=p_entry.get("file_id"))
                if p_f:
                    try:
                        p_card = MemoryCard.parse_markdown(self.adapter.get_file_content(p_f.file_id))
                        curr_pred = p_card.supersedes
                    except Exception:
                        break
                else:
                    break

            superseded_by_chain = []
            curr_succ = current_card.superseded_by
            visited_succ = {card_id}
            while curr_succ and curr_succ in snap.get("cards", {}):
                if curr_succ in visited_succ:
                    raise StorageInconsistentError("Cycle detected in successor history links.")
                visited_succ.add(curr_succ)
                superseded_by_chain.append(curr_succ)
                s_entry = snap["cards"][curr_succ]
                s_f = self.resolve_drive_file(root_folder.file_id, s_entry["filename"], expected_file_id=s_entry.get("file_id"))
                if s_f:
                    try:
                        s_card = MemoryCard.parse_markdown(self.adapter.get_file_content(s_f.file_id))
                        curr_succ = s_card.superseded_by
                    except Exception:
                        break
                else:
                    break

            return {
                "card_id": card_id,
                "current_revision": current_card.revision,
                "current_status": current_card.status.value,
                "supersedes": current_card.supersedes,
                "superseded_by": current_card.superseded_by,
                "revisions": revisions_history,
                "correction_links": {
                    "supersedes_chain": supersedes_chain,
                    "superseded_by_chain": superseded_by_chain,
                },
                "total_revisions": len(revisions_history),
                "has_hash_matched_archives": any(r.get("archive_status") == "HASH_MATCHED_ARCHIVE" for r in revisions_history),
            }
        finally:
            self.lock.release()

    get_card_history = read_card_history

    @staticmethod
    def _evaluate_card_sources(card: MemoryCard) -> Tuple[List[str], Dict[str, Any]]:
        """Evaluate card source references for provenance warnings and verification summary.

        Ensures absent, unknown, fictional, or unverified sources are clearly flagged
        in read and search results without presenting them as verified.
        """
        warnings = []
        source_refs = card.source_refs or []

        if not source_refs:
            warnings.append(
                f"Provenance warning: Card '{card.id}' has no recorded source references; source provenance is absent and unverified."
            )
            summary = {
                "is_verified": False,
                "has_sources": False,
                "verification_state": "absent",
                "unverified_sources": [],
                "unknown_sources": [],
                "fictional_unverified_sources": [],
                "verified_sources": [],
            }
            return warnings, summary

        unverified_sources = []
        unknown_sources = []
        fictional_unverified_sources = []
        verified_sources = []

        for sref in source_refs:
            vstate = sref.verification_state
            vstate_val = vstate.value if isinstance(vstate, SourceVerificationState) else str(vstate)

            if vstate_val == SourceVerificationState.UNKNOWN.value:
                unknown_sources.append(sref.ref_id)
                warnings.append(
                    f"Provenance warning: Source reference '{sref.ref_id}' verification state is 'unknown'; origin and facts are unconfirmed."
                )
            elif vstate_val == SourceVerificationState.FICTIONAL_UNVERIFIED.value:
                fictional_unverified_sources.append(sref.ref_id)
                warnings.append(
                    f"Provenance warning: Source reference '{sref.ref_id}' is explicitly 'fictional_unverified'."
                )
            elif vstate_val == SourceVerificationState.UNVERIFIED.value:
                unverified_sources.append(sref.ref_id)
                warnings.append(
                    f"Provenance warning: Source reference '{sref.ref_id}' is 'unverified'."
                )
            elif vstate_val == SourceVerificationState.VERIFIED.value:
                if not card.verified_at:
                    unverified_sources.append(sref.ref_id)
                    warnings.append(
                        f"Provenance warning: Source reference '{sref.ref_id}' claims verified state but card lacks 'verified_at' timestamp."
                    )
                else:
                    verified_sources.append(sref.ref_id)
            else:
                unverified_sources.append(sref.ref_id)
                warnings.append(
                    f"Provenance warning: Source reference '{sref.ref_id}' has unrecognized verification state '{vstate_val}'."
                )

        is_verified = (
            len(verified_sources) > 0
            and len(unknown_sources) == 0
            and len(fictional_unverified_sources) == 0
            and len(unverified_sources) == 0
            and card.verified_at is not None
        )

        overall_state = "verified" if is_verified else (
            "unknown" if unknown_sources else (
                "fictional_unverified" if fictional_unverified_sources else "unverified"
            )
        )

        summary = {
            "is_verified": is_verified,
            "has_sources": True,
            "verification_state": overall_state,
            "unverified_sources": unverified_sources,
            "unknown_sources": unknown_sources,
            "fictional_unverified_sources": fictional_unverified_sources,
            "verified_sources": verified_sources,
        }
        return warnings, summary

    def _evaluate_card_approval_provenance(
        self,
        card: MemoryCard,
        snap: Optional[Dict[str, Any]],
        root_folder_id: str,
    ) -> Tuple[List[str], Dict[str, Any]]:
        """Evaluate approval provenance from hash-covered event history on Drive.

        The only trusted classification in this experiment is simulated test approval.
        Any unkeyed or self-declared human authorization is never labeled as verified.
        Simulated metadata is explicitly labeled as self-reported and unverified.
        Old records missing this field return 'unknown'.
        Unmatched, invalid, or unbound events return 'unknown'.
        Tampered or malformed event logs fail closed.
        Original creation approval is kept strictly separate from later supersession.
        """
        warnings = []
        ev_filename = f"{card.id}-events.jsonl"
        snap_logs = snap.get("event_logs", {}) if snap else {}
        exp_ev = snap_logs.get(ev_filename)

        # Attempt to locate event log on Drive
        try:
            ev_file = self.resolve_drive_file(
                root_folder_id,
                ev_filename,
                expected_file_id=exp_ev.get("file_id") if exp_ev else None,
            )
        except ExternalEditDetectedError:
            raise
        except Exception:
            ev_file = None

        if not ev_file:
            warnings.append(
                f"Approval provenance warning: Event log '{ev_filename}' not found on Drive; approval state is unknown."
            )
            return warnings, {
                "classification": "unknown",
                "is_simulated": False,
                "is_verified_approval": False,
                "is_verified_human_authorization": False,
                "status": "absent",
                "actor": None,
                "action": None,
                "digest": None,
                "disclaimer": "Event log absent from Drive.",
            }

        # Check content against snapshot hash if indexed
        ev_raw = self.adapter.get_file_content(ev_file.file_id)
        actual_hash = hashlib.sha256(ev_raw.encode("utf-8")).hexdigest()
        if exp_ev and exp_ev.get("sha256") and actual_hash != exp_ev["sha256"]:
            raise ExternalEditDetectedError(
                f"Event log '{ev_filename}' content hash mismatch: expected sha256:{exp_ev['sha256']}, got sha256:{actual_hash}."
            )

        # Parse JSONL lines
        events = []
        for idx, line in enumerate(ev_raw.strip().split("\n")):
            line_str = line.strip()
            if not line_str:
                continue
            try:
                parsed = json.loads(line_str)
                if not isinstance(parsed, dict):
                    raise ValueError("Event line must be a JSON object.")
                events.append(parsed)
            except Exception as e:
                raise StorageInconsistentError(
                    f"Event log '{ev_filename}' line {idx + 1} contains malformed or corrupted JSON: {e}"
                )

        if not events:
            warnings.append(f"Approval provenance warning: Event log '{ev_filename}' is empty; approval state is unknown.")
            return warnings, {
                "classification": "unknown",
                "is_simulated": False,
                "is_verified_approval": False,
                "is_verified_human_authorization": False,
                "status": "empty",
                "actor": None,
                "action": None,
                "digest": None,
                "disclaimer": "Event log is empty.",
            }

        # Keep original creation/authoring approval separate from later supersession:
        # 1. Content authoring events (create / update / supersede for successor)
        content_events = [
            e for e in events
            if isinstance(e, dict)
            and e.get("card_id") == card.id
            and e.get("action") in ("create", "update", "supersede")
        ]
        # 2. Supersession events (superseded for predecessor)
        supersede_events = [
            e for e in events
            if isinstance(e, dict)
            and e.get("card_id") == card.id
            and e.get("action") == "superseded"
        ]
        # 3. Resolution events (resolved for pending card)
        resolution_events = [
            e for e in events
            if isinstance(e, dict)
            and e.get("card_id") == card.id
            and e.get("action") == "resolved"
        ]

        if not content_events:
            warnings.append(
                f"Approval provenance warning: No matching authoring event record found for card '{card.id}'; "
                "approval state is unbound and classified as unknown."
            )
            return warnings, {
                "classification": "unknown",
                "is_simulated": False,
                "is_verified_approval": False,
                "is_verified_human_authorization": False,
                "status": "unbound_event",
                "actor": None,
                "action": None,
                "digest": None,
                "disclaimer": "No content authoring event found for card.",
            }

        # For an active or pending card, content authoring event must match card.revision
        if card.status in (CardStatus.ACTIVE, CardStatus.PENDING_RESOLUTION):
            matching_content = [e for e in content_events if e.get("revision") == card.revision]
            if not matching_content:
                warnings.append(
                    f"Approval provenance warning: No authoring event matching revision {card.revision} for card '{card.id}'; "
                    "approval state is unbound and classified as unknown."
                )
                return warnings, {
                    "classification": "unknown",
                    "is_simulated": False,
                    "is_verified_approval": False,
                    "is_verified_human_authorization": False,
                    "status": "unbound_event",
                    "actor": None,
                    "action": None,
                    "digest": None,
                    "disclaimer": "Unmatched event revision; approval state cannot be verified.",
                }
            ev = matching_content[-1]
        else:
            # Superseded card: evaluate original content authoring event, keeping creation separate from supersession
            ev = content_events[-1]

        actor = ev.get("actor")
        action = ev.get("action")
        digest = ev.get("digest")
        raw_class = ev.get("approval_classification")
        raw_sim = ev.get("is_simulated")

        # Strict boolean validation: absent/non-boolean values must NOT default to True
        if type(raw_sim) is not bool:
            is_sim = None
        else:
            is_sim = raw_sim

        # 1. Missing approval classification (old / legacy record)
        if raw_class is None:
            warnings.append(
                f"Approval provenance warning: Card '{card.id}' event history lacks explicit approval classification; "
                "treated as unknown legacy record."
            )
            summary = {
                "classification": "unknown",
                "is_simulated": False,
                "is_verified_approval": False,
                "is_verified_human_authorization": False,
                "status": "unknown_legacy_record",
                "actor": actor,
                "action": action,
                "digest": digest,
                "disclaimer": "Historical legacy record without explicit approval classification.",
            }
        else:
            # 2. Strict digest validation: must be a well-formed sha256 hex digest
            digest_re = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
            if not isinstance(digest, str) or not digest_re.match(digest):
                warnings.append(
                    f"Approval provenance warning: Card '{card.id}' has invalid or unbound digest format '{digest}'; "
                    "classified as unknown."
                )
                summary = {
                    "classification": "unknown",
                    "is_simulated": False,
                    "is_verified_approval": False,
                    "is_verified_human_authorization": False,
                    "status": "invalid_digest",
                    "actor": actor,
                    "action": action,
                    "digest": digest,
                    "disclaimer": "Invalid or missing cryptographic digest format.",
                }
            else:
                # 3. Card content binding validation: if active and event records sha256, verify it matches rendered card content
                card_content_hash = hashlib.sha256(card.render_markdown().encode("utf-8")).hexdigest()
                ev_card_hash = ev.get("sha256")
                if card.status == CardStatus.ACTIVE and ev_card_hash and ev_card_hash != card_content_hash:
                    warnings.append(
                        f"Approval provenance warning: Event card hash mismatch on '{card.id}': "
                        f"event records sha256:{ev_card_hash} but current card hash is sha256:{card_content_hash}; "
                        "approval is unbound to current card content."
                    )
                    summary = {
                        "classification": "unknown",
                        "is_simulated": False,
                        "is_verified_approval": False,
                        "is_verified_human_authorization": False,
                        "status": "unbound_card_hash",
                        "actor": actor,
                        "action": action,
                        "digest": digest,
                        "disclaimer": "Event content hash does not match current card content.",
                    }
                elif raw_class == "simulated_test_approval":
                    if is_sim is True:
                        warnings.append(
                            f"Approval provenance notice: Card '{card.id}' carries self-reported simulation metadata; "
                            "simulated approval flags do not authenticate events or verify human authorization."
                        )
                        summary = {
                            "classification": "simulated_test_approval",
                            "is_simulated": True,
                            "is_verified_approval": False,            # ALWAYS False: unkeyed simulation cannot authenticate events
                            "is_verified_human_authorization": False,  # ALWAYS False
                            "status": "self_reported_simulation",
                            "actor": actor,
                            "action": action,
                            "digest": digest,
                            "disclaimer": "Simulation metadata is self-reported and unverified. Unkeyed simulation flags cannot authenticate events or verify human consent.",
                        }
                    else:
                        warnings.append(
                            f"Approval provenance warning: Card '{card.id}' has inconsistent approval metadata: "
                            f"claims 'simulated_test_approval' but is_simulated={raw_sim!r}."
                        )
                        summary = {
                            "classification": "unknown",
                            "is_simulated": False,
                            "is_verified_approval": False,
                            "is_verified_human_authorization": False,
                            "status": "inconsistent_approval_metadata",
                            "actor": actor,
                            "action": action,
                            "digest": digest,
                            "disclaimer": "Inconsistent approval metadata detected.",
                        }
                elif raw_class == "routine_ai_managed":
                    if is_sim is False:
                        summary = {
                            "classification": "routine_ai_managed",
                            "is_simulated": False,
                            "is_verified_approval": True,
                            "is_verified_human_authorization": False,
                            "status": "routine_ai_managed",
                            "actor": actor,
                            "action": action,
                            "digest": digest,
                            "disclaimer": "Routine AI-managed memory record. Managed autonomously by the AI secretary without per-write human approval.",
                        }
                    else:
                        warnings.append(
                            f"Approval provenance warning: Card '{card.id}' has inconsistent approval metadata: "
                            f"claims 'routine_ai_managed' but is_simulated={raw_sim!r}."
                        )
                        summary = {
                            "classification": "unknown",
                            "is_simulated": False,
                            "is_verified_approval": False,
                            "is_verified_human_authorization": False,
                            "status": "inconsistent_approval_metadata",
                            "actor": actor,
                            "action": action,
                            "digest": digest,
                            "disclaimer": "Inconsistent approval metadata detected.",
                        }
                elif raw_class in ("human_authorization", "verified_human_authorization") or is_sim is False:
                    warnings.append(
                        f"Approval provenance warning: Card '{card.id}' claims human authorization; "
                        "unkeyed/self-declared records are untrusted in this experiment and classified as unknown."
                    )
                    summary = {
                        "classification": "unknown",
                        "is_simulated": False,
                        "is_verified_approval": False,            # ALWAYS False
                        "is_verified_human_authorization": False,  # ALWAYS False
                        "status": "untrusted_human_claim",
                        "actor": actor,
                        "action": action,
                        "digest": digest,
                        "disclaimer": "Unkeyed self-declared human authorization is untrusted and cannot prove consent.",
                    }
                else:
                    warnings.append(
                        f"Approval provenance warning: Card '{card.id}' has unrecognized approval classification '{raw_class}'; "
                        "classified as unknown."
                    )
                    summary = {
                        "classification": "unknown",
                        "is_simulated": False,
                        "is_verified_approval": False,
                        "is_verified_human_authorization": False,
                        "status": "unrecognized_classification",
                        "actor": actor,
                        "action": action,
                        "digest": digest,
                        "disclaimer": "Unrecognized approval classification.",
                    }

        # If card is superseded, record separate supersession provenance without overwriting content creation approval
        if card.status == CardStatus.SUPERSEDED and supersede_events:
            sup_ev = supersede_events[-1]
            summary["supersession_provenance"] = {
                "is_superseded": True,
                "superseded_by": sup_ev.get("superseded_by"),
                "superseding_tx_id": sup_ev.get("tx_id"),
                "superseding_approval_classification": sup_ev.get("approval_classification"),
                "superseding_is_simulated": sup_ev.get("is_simulated"),
            }

        # If card is resolved, record separate resolution provenance without overwriting content creation approval
        if card.status == CardStatus.RESOLVED and resolution_events:
            res_ev = resolution_events[-1]
            summary["resolution_provenance"] = {
                "is_resolved": True,
                "resolved_to": res_ev.get("resolved_to"),
                "resolved_target": res_ev.get("resolved_target"),
                "resolving_tx_id": res_ev.get("tx_id"),
                "actor": res_ev.get("actor"),
                "resolving_approval_classification": res_ev.get("approval_classification"),
                "resolving_is_simulated": res_ev.get("is_simulated"),
            }

        return warnings, summary

    def read_commit_marker(self, tx_id: str) -> Dict[str, Any]:
        """Read and interpret commit marker from Drive holding shared lock (LOCK_SH).

        Fails closed on any active uncommitted transaction journal.
        Fails closed on any invalid, missing, or corrupted snapshot in the active chain.
        Strictly rejects orphan snapshots not part of the verified active chain.
        Never labels marker content authenticated or approval verified.
        Never echoes raw marker content, unvalidated free-text values, or unexpected keys.
        Reports marker integrity as 'unknown' because markers lack a stored hash in snapshot state.
        Preserves legacy read behavior where safely possible.
        """
        # 1. Strict validation of tx_id format BEFORE any path, lock, or network operation
        if not isinstance(tx_id, str) or not re.fullmatch(r"tx-[0-9a-f]{8}", tx_id):
            raise ValueError("Invalid tx_id format: must match exact regex '^tx-[0-9a-f]{8}$'.")

        self.lock.acquire_shared(non_blocking=True)
        try:
            # 2. Refuse any active uncommitted transaction journal
            if self.journal_file.is_file():
                raise StorageInconsistentError(
                    f"Commit marker read rejected: active uncommitted transaction journal present at '{self.journal_file}'."
                )

            # 3. Strict active snapshot chain verification: fails closed on corrupted/tampered chain
            verified_chain = self.get_verified_active_snapshot_chain()

            # 4. Locate commit marker on Drive
            root_folder = self.adapter.find_root_folder(self.drive_folder_name)
            if not root_folder:
                raise FileNotFoundError(f"Root folder '{self.drive_folder_name}' not found on Drive.")

            marker_name = f"committed-tx-{tx_id}.json"
            marker_file = self.resolve_drive_file(root_folder.file_id, marker_name)
            if not marker_file:
                raise FileNotFoundError(f"Commit marker '{marker_name}' not found on Drive.")

            raw_content = self.adapter.get_file_content(marker_file.file_id)
            try:
                data = json.loads(raw_content)
                if not isinstance(data, dict):
                    raise ValueError("Commit marker content must be a JSON object.")
            except Exception:
                raise StorageInconsistentError("Commit marker on Drive contains malformed JSON.")

            if data.get("status") != "COMMITTED" or data.get("tx_id") != tx_id:
                raise StorageInconsistentError("Commit marker on Drive has invalid status or tx_id mismatch.")

            warnings = []

            # 5. Filter unexpected keys without echoing key names into warnings or output
            allowed_keys = {
                "tx_id",
                "status",
                "card_id",
                "predecessor_id",
                "approval_classification",
                "is_simulated",
                "committed_at",
                "recovered",
            }
            extra_keys = set(data.keys()) - allowed_keys
            if extra_keys:
                warnings.append(
                    f"Commit marker contains {len(extra_keys)} unexpected unvalidated fields; ignored."
                )

            # 6. Check verified linkage to the active snapshot chain (reject orphan snapshots)
            matching_snap = next((s for s in verified_chain if s.get("tx_id") == tx_id), None)
            is_bound_to_local_state = matching_snap is not None

            raw_card_id = data.get("card_id")
            marker_card_id = None
            if is_bound_to_local_state and matching_snap:
                # Determine cards actually mutated by this specific transaction
                # Do NOT treat cumulative snapshot card membership as proof this transaction wrote that card
                seq = matching_snap.get("sequence", 0)
                parent_cards = None
                if seq <= 1:
                    parent_cards = {}
                else:
                    parent_snap = next((s for s in verified_chain if s.get("sequence") == seq - 1), None)
                    if parent_snap is not None:
                        parent_cards = parent_snap.get("cards", {})

                if parent_cards is None:
                    # Broken lineage or missing parent snapshot: legacy ambiguity remains unknown
                    is_bound_to_local_state = False
                    warnings.append(
                        "Transaction card linkage is ambiguous due to missing parent snapshot in active chain; treated as unknown."
                    )
                else:
                    snap_cards = matching_snap.get("cards", {})
                    mutated_cards = set()
                    for cid, centry in snap_cards.items():
                        if cid not in parent_cards:
                            mutated_cards.add(cid)
                        else:
                            pentry = parent_cards[cid]
                            if (
                                centry.get("revision") != pentry.get("revision")
                                or centry.get("sha256") != pentry.get("sha256")
                                or centry.get("status") != pentry.get("status")
                            ):
                                mutated_cards.add(cid)

                    if not raw_card_id or raw_card_id not in snap_cards:
                        is_bound_to_local_state = False
                        warnings.append(
                            "Commit marker specifies card_id not present in verified snapshot cards; linkage broken."
                        )
                    elif raw_card_id not in mutated_cards:
                        is_bound_to_local_state = False
                        warnings.append(
                            "Commit marker specifies card_id not mutated by this transaction in verified snapshot; linkage broken."
                        )
                    else:
                        marker_card_id = raw_card_id

            if not is_bound_to_local_state:
                warnings.append(
                    "Commit marker lacks verified linkage to active snapshot chain; "
                    "treated as unbound or forged marker on Drive. Raw untrusted marker content is omitted."
                )
                return {
                    "tx_id": tx_id,
                    "status": "unknown",
                    "card_id": None,
                    "predecessor_id": None,
                    "committed_at": None,
                    "recovered": False,
                    "approval_classification": "unknown",
                    "is_simulated": False,
                    "is_verified_approval": False,            # ALWAYS False: unkeyed marker cannot authenticate
                    "is_verified_human_authorization": False,  # ALWAYS False: unkeyed marker cannot verify consent
                    "approval_status": "unbound_or_forged_marker",
                    "marker_integrity": "unknown",
                    "warnings": warnings,
                    "raw_marker": None,
                    "disclaimer": "Unbound commit marker on Drive lacks verified linkage to active snapshot chain; untrusted raw content omitted.",
                }

            # 7. Validate predecessor_id against matching snapshot card
            raw_predecessor_id = data.get("predecessor_id")
            predecessor_id = None
            if marker_card_id and marker_card_id in matching_snap.get("cards", {}):
                snap_card_entry = matching_snap["cards"][marker_card_id]
                expected_pred = snap_card_entry.get("supersedes")
                if raw_predecessor_id == expected_pred:
                    predecessor_id = expected_pred
                elif raw_predecessor_id is not None:
                    warnings.append(
                        "Commit marker predecessor_id does not match snapshot card supersedes link."
                    )
                    predecessor_id = expected_pred
                else:
                    predecessor_id = expected_pred

            # 8. Validate committed_at ISO timestamp
            raw_committed_at = data.get("committed_at")
            committed_at = None
            if isinstance(raw_committed_at, str):
                try:
                    datetime.fromisoformat(raw_committed_at.replace("Z", "+00:00"))
                    committed_at = raw_committed_at
                except Exception:
                    warnings.append("Commit marker committed_at is not a valid ISO timestamp.")

            # 9. Marker integrity is explicitly UNKNOWN because snapshot does NOT store marker hash
            warnings.append(
                "Marker integrity is unknown: commit marker content lacks a cryptographically stored hash in local snapshot state and cannot be verified against tampering."
            )

            # 10. Parse classification and strict boolean is_simulated
            raw_class = data.get("approval_classification")
            raw_sim = data.get("is_simulated")

            # Strict boolean parsing: absent legacy values must NOT default to True
            if type(raw_sim) is not bool:
                is_sim = False
                warnings.append("Commit marker lacks strict boolean is_simulated; treated as unknown legacy record.")
                classification = "unknown"
                approval_status = "unknown_legacy_record"
            elif raw_class is None:
                is_sim = False
                classification = "unknown"
                warnings.append("Commit marker lacks approval_classification; treated as unknown legacy record.")
                approval_status = "unknown_legacy_record"
            elif raw_class == "simulated_test_approval" and raw_sim is True:
                classification = "simulated_test_approval"
                is_sim = True
                approval_status = "self_reported_simulation"
                warnings.append(
                    "Commit marker carries self-reported simulation metadata; unkeyed flags cannot authenticate events."
                )
            elif raw_class == "routine_ai_managed" and raw_sim is False:
                classification = "routine_ai_managed"
                is_sim = False
                approval_status = "routine_ai_managed"
            elif raw_class in ("human_authorization", "verified_human_authorization") or raw_sim is False:
                classification = "unknown"
                is_sim = False
                approval_status = "untrusted_human_claim"
                warnings.append("Commit marker claims human authorization; unkeyed records are untrusted and classified as unknown.")
            else:
                classification = "unknown"
                is_sim = False
                approval_status = "unrecognized_classification"
                warnings.append("Commit marker has unrecognized or inconsistent approval classification; classified as unknown.")

            return {
                "tx_id": tx_id,
                "status": "COMMITTED",
                "card_id": marker_card_id,
                "predecessor_id": predecessor_id,
                "committed_at": committed_at,
                "recovered": bool(data.get("recovered", False)),
                "approval_classification": classification,
                "is_simulated": is_sim is True,
                "is_verified_approval": False,            # ALWAYS False
                "is_verified_human_authorization": False,  # ALWAYS False
                "approval_status": approval_status,
                "marker_integrity": "unknown",             # Explicitly unknown: no stored hash
                "warnings": warnings,
                "raw_marker": None,                       # NEVER echo raw marker content
                "disclaimer": "Commit marker simulation flags are self-reported and unverified; marker integrity is unknown as Drive markers lack stored hashes in local snapshot state.",
            }
        finally:
            self.lock.release()

    def search(self, query: str) -> Dict[str, Any]:
        """Search across cards in active snapshot holding shared cross-process lock (LOCK_SH).

        Performs multi-token keyword/substring search across card metadata and body markdown.
        Read-safe: does NOT create Drive folders or mutate state under shared read lock.
        Validates content hash against active snapshot and fails closed on tampering.
        Flags absent, unknown, or unverified sources on each match.
        """
        self.lock.acquire_shared(non_blocking=True)
        try:
            root_folder = self.adapter.find_root_folder(self.drive_folder_name)
            if not root_folder:
                raise FileNotFoundError(f"Root folder '{self.drive_folder_name}' not found on Drive.")

            if self.journal_file.is_file():
                raise StorageInconsistentError("Search rejected: uncommitted transaction journal active.")

            # Integrity check on search: verify Drive folder state against active snapshot
            self.detect_external_edits(root_folder.file_id)

            snap = self.get_active_snapshot()
            if not snap or not snap.get("cards"):
                return {
                    "query": query,
                    "total_matches": 0,
                    "unverified_matches_count": 0,
                    "active_matches": [],
                    "superseded_matches": [],
                    "archived_matches": [],
                    "disclaimer": "Search results are token/keyword candidate matches from indexed snapshot cards. This is lexical token search, not semantic search. A zero-result search means 'not found' in indexed cards, not proof of nonexistence.",
                }

            tokens = [t.lower() for t in query.strip().split() if t]

            active_matches = []
            superseded_matches = []
            archived_matches = []
            pending_matches = []
            resolved_matches = []
            unverified_count = 0

            for card_id, card_entry in snap["cards"].items():
                card_f = self.resolve_drive_file(
                    root_folder.file_id, card_entry["filename"], expected_file_id=card_entry.get("file_id")
                )
                if not card_f:
                    raise FileNotFoundError(f"Card file '{card_entry['filename']}' missing from Drive.")

                card_raw = self.adapter.get_file_content(card_f.file_id)
                actual_card_hash = hashlib.sha256(card_raw.encode("utf-8")).hexdigest()
                if card_entry.get("sha256") and actual_card_hash != card_entry["sha256"]:
                    raise ExternalEditDetectedError(
                        f"Content corruption detected on '{card_entry['filename']}': expected sha256:{card_entry['sha256']}, got sha256:{actual_card_hash}."
                    )

                card = MemoryCard.parse_markdown(card_raw)
                searchable_text = f"{card.id} {card.title} {card.summary} {' '.join(card.tags)} {card.decision or ''} {card.reason or ''} {card.body_markdown}".lower()

                if not tokens or all(tok in searchable_text for tok in tokens):
                    source_warnings, source_summary = self._evaluate_card_sources(card)
                    appr_warnings, appr_summary = self._evaluate_card_approval_provenance(card, snap, root_folder.file_id)
                    if not source_summary["is_verified"]:
                        unverified_count += 1

                    match_info = {
                        "id": card.id,
                        "title": card.title,
                        "summary": card.summary,
                        "status": card.status.value,
                        "revision": card.revision,
                        "tags": card.tags,
                        "supersedes": card.supersedes,
                        "superseded_by": card.superseded_by,
                        "source_verification_state": source_summary["verification_state"],
                        "is_presented_as_verified": source_summary["is_verified"],
                        "approval_classification": appr_summary["classification"],
                        "is_simulated_approval": appr_summary["is_simulated"],
                        "is_verified_authorization": False,
                        "source_warnings": source_warnings,
                        "approval_warnings": appr_warnings,
                    }
                    if card.status == CardStatus.ACTIVE:
                        active_matches.append(match_info)
                    elif card.status == CardStatus.SUPERSEDED:
                        superseded_matches.append(match_info)
                    elif card.status == CardStatus.ARCHIVED:
                        archived_matches.append(match_info)
                    elif card.status == CardStatus.PENDING_RESOLUTION:
                        pending_matches.append(match_info)
                    elif card.status == CardStatus.RESOLVED:
                        resolved_matches.append(match_info)

            total = len(active_matches) + len(superseded_matches) + len(archived_matches) + len(pending_matches) + len(resolved_matches)
            return {
                "query": query,
                "total_matches": total,
                "unverified_matches_count": unverified_count,
                "active_matches": active_matches,
                "superseded_matches": superseded_matches,
                "archived_matches": archived_matches,
                "pending_matches": pending_matches,
                "resolved_matches": resolved_matches,
                "disclaimer": "Search results are token/keyword candidate matches from indexed snapshot cards. This is lexical token search, not semantic search. A zero-result search means 'not found' in indexed cards, not proof of nonexistence.",
            }
        finally:
            self.lock.release()
