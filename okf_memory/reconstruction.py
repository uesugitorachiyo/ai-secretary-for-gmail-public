"""Safe read-only memory reconstruction and inspection from Google Drive.

DESIGN & ARCHITECTURAL DISCLOSURES:
1. Read-Only Invariant:
   - Performs ZERO mutating operations on Google Drive (no create_file, update_file, delete_file, create_folder).
   - Performs ZERO auto-promotion of inferred snapshots into authoritative local state.
   - Does NOT mutate or overwrite any existing local state files.

2. Reconstruction Limits & Integrity Boundaries:
   - Google Drive cloud storage alone does NOT provide atomic multi-file commits, linearizable
     concurrency, ETag CAS preconditions, or single-writer mutual exclusion.
   - An inferred reconstruction from Drive files is strictly a READ-ONLY VIEW.
   - It CANNOT guarantee write safety or safe write resumption (is_safe_for_writes is ALWAYS False).
   - Inferred state must disclose all observed uncertainties, missing markers, partial staged files,
     and ambiguities.

3. Completeness & Anomaly Detection:
   - Verifies card markdown header syntax and content hashes.
   - Correlates card files with event logs (events.jsonl) and commit markers (committed-tx-*.json).
   - Detects partial/interrupted transactions (uncleaned staged-* files without commit markers).
   - Detects missing audit trails, duplicate card files, hash divergences, and broken supersession links.
"""

import re
import json
import hashlib
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Tuple, Set

from .models import (
    MemoryCard,
    CardStatus,
    SourceRef,
    SourceVerificationState,
    StorageInconsistentError,
)
from .drive_adapter import BaseDriveAdapter, DriveFileInfo


CARD_FILENAME_RE = re.compile(r"^(okf-[0-9a-zA-Z_-]+)\.md$")
EVENT_LOG_RE = re.compile(r"^(okf-[0-9a-zA-Z_-]+)-events\.jsonl$")
COMMIT_MARKER_RE = re.compile(r"^committed-tx-(tx-[0-9a-zA-Z_-]{4,32})\.json$")
ABORT_MARKER_RE = re.compile(r"^aborted-tx-(tx-[0-9a-zA-Z_-]{4,32})\.json$")
STAGED_TX_RE = re.compile(r"^staged-tx-(tx-[0-9a-zA-Z_-]{4,32})\.json$")
STAGED_FILE_RE = re.compile(r"^staged-(tx-[0-9a-zA-Z_-]{4,32})-(.+)$")
HISTORY_FILE_STRICT_RE = re.compile(r"^history-(okf-[0-9a-zA-Z_-]+)-r([0-9]+)-([0-9a-fA-F]{64})\.md$")
HISTORY_FILE_LOOSE_RE = re.compile(r"^history-(okf-[0-9a-zA-Z_-]+)-r([0-9]+)-([0-9a-fA-F]{8,64})\.md$")
HISTORY_FILE_RE = HISTORY_FILE_LOOSE_RE

MAX_ALLOWED_REVISION = 10_000
MAX_REVISION_SPAN = 500


@dataclass
class ReconstructedCardInfo:
    card: MemoryCard
    file_id: str
    filename: str
    sha256: str
    has_duplicate_files: bool = False
    has_event_log: bool = False
    event_log_file_id: Optional[str] = None
    event_count: int = 0
    latest_event_tx_id: Optional[str] = None
    has_commit_marker: bool = False
    commit_marker_file_id: Optional[str] = None
    is_hash_verified: bool = False
    creation_revision: Optional[int] = None
    is_creation_verified: bool = False
    creation_evidence_note: Optional[str] = None
    history_revisions: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    anomalies: List[str] = field(default_factory=list)


@dataclass
class ReconstructedMemoryView:
    status: str  # "INFERRED_READ_ONLY"
    completeness: str  # Observed checks only; complete inventory and freshness are unknown.
    is_safe_for_writes: bool  # Always False
    total_files_on_drive: int
    active_cards: Dict[str, Dict[str, Any]]
    superseded_cards: Dict[str, Dict[str, Any]]
    pending_resolution_cards: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    resolved_cards: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    non_active_cards: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    all_cards: Dict[str, ReconstructedCardInfo] = field(default_factory=dict)
    committed_transactions: List[str] = field(default_factory=list)
    uncommitted_staged_files: List[str] = field(default_factory=list)
    anomalies_and_uncertainties: List[str] = field(default_factory=list)
    reconstructed_at: str = ""
    integrity_observation_disclaimer: str = (
        "All SHA-256 hashes, file names, commit markers, and event logs are unkeyed integrity observations "
        "over Drive storage state. They do NOT provide cryptographic authenticity, non-repudiation, "
        "proof of completeness, or cloud storage immutability. An inferred view remains strictly read-only."
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "completeness": self.completeness,
            "is_safe_for_writes": self.is_safe_for_writes,
            "total_files_on_drive": self.total_files_on_drive,
            "total_active_cards": len(self.active_cards),
            "total_superseded_cards": len(self.superseded_cards),
            "total_pending_resolution_cards": len(self.pending_resolution_cards),
            "total_resolved_cards": len(self.resolved_cards),
            "total_non_active_cards": len(self.non_active_cards),
            "active_cards": self.active_cards,
            "superseded_cards": self.superseded_cards,
            "pending_resolution_cards": self.pending_resolution_cards,
            "resolved_cards": self.resolved_cards,
            "non_active_cards": self.non_active_cards,
            "committed_transactions": self.committed_transactions,
            "uncommitted_staged_files": self.uncommitted_staged_files,
            "anomalies_and_uncertainties": self.anomalies_and_uncertainties,
            "reconstructed_at": self.reconstructed_at,
            "integrity_observation_disclaimer": self.integrity_observation_disclaimer,
        }


class DriveMemoryReconstructor:
    """Safe, read-only memory reconstruction from Google Drive storage files.
    
    Operates without local snapshot files, without modifying any local state,
    and without mutating Google Drive.
    """

    def __init__(self, adapter: BaseDriveAdapter, folder_id: Optional[str] = None):
        self.adapter = adapter
        self.folder_id = folder_id or getattr(adapter, "dedicated_folder_id", None)
        if not self.folder_id:
            raise ValueError("DriveMemoryReconstructor requires a target folder_id or adapter with dedicated_folder_id.")

    def reconstruct(self) -> ReconstructedMemoryView:
        """Inspect Drive files and reconstruct a safe read-only memory view with completeness validation.
        
        STRICT READ-ONLY: Never writes to Drive, never auto-promotes snapshots.
        """
        all_files = self.adapter.list_files(parent_id=self.folder_id)

        card_files: Dict[str, List[DriveFileInfo]] = {}
        event_files: Dict[str, List[DriveFileInfo]] = {}
        commit_markers: Dict[str, List[DriveFileInfo]] = {}
        abort_markers: Dict[str, List[DriveFileInfo]] = {}
        staged_files: List[DriveFileInfo] = []
        history_files: Dict[str, List[Tuple[int, str, DriveFileInfo]]] = {}
        unknown_files: List[DriveFileInfo] = []

        anomalies: List[str] = []

        # 1. Classify files
        for f in all_files:
            m_card = CARD_FILENAME_RE.match(f.name)
            if m_card:
                cid = m_card.group(1)
                card_files.setdefault(cid, []).append(f)
                continue

            m_ev = EVENT_LOG_RE.match(f.name)
            if m_ev:
                cid = m_ev.group(1)
                event_files.setdefault(cid, []).append(f)
                continue

            m_hist = HISTORY_FILE_LOOSE_RE.match(f.name)
            if m_hist:
                cid = m_hist.group(1)
                rev = int(m_hist.group(2))
                h_hash = m_hist.group(3).lower()
                if len(h_hash) < 64:
                    anomalies.append(
                        f"Truncated hash prefix in history archive filename '{f.name}': "
                        f"found {len(h_hash)} hex chars, expected full 64-character SHA-256 digest. "
                        "Unkeyed prefix match cannot guarantee content integrity."
                    )
                history_files.setdefault(cid, []).append((rev, h_hash, f))
                continue

            m_com = COMMIT_MARKER_RE.match(f.name)
            if m_com:
                tx_id = m_com.group(1)
                commit_markers.setdefault(tx_id, []).append(f)
                continue

            m_ab = ABORT_MARKER_RE.match(f.name)
            if m_ab:
                tx_id = m_ab.group(1)
                abort_markers.setdefault(tx_id, []).append(f)
                continue

            if f.name.startswith("staged-"):
                staged_files.append(f)
                continue

            unknown_files.append(f)

        if unknown_files:
            anomalies.append(
                f"Unknown unmapped file(s) found on Drive: {[f.name for f in unknown_files]}."
            )

        # Detect duplicate event files, commit markers, and abort markers
        for cid, ev_list in event_files.items():
            if len(ev_list) > 1:
                anomalies.append(
                    f"Duplicate file conflict: multiple event logs ({len(ev_list)}) for '{cid}'."
                )

        for tx_id, cm_list in commit_markers.items():
            if len(cm_list) > 1:
                anomalies.append(
                    f"Duplicate file conflict: multiple commit markers ({len(cm_list)}) for '{tx_id}'."
                )

        for tx_id, ab_list in abort_markers.items():
            if len(ab_list) > 1:
                anomalies.append(
                    f"Duplicate file conflict: multiple abort markers ({len(ab_list)}) for '{tx_id}'."
                )

        conflicting_txs = set(commit_markers.keys()) & set(abort_markers.keys())
        for ctx_id in conflicting_txs:
            anomalies.append(
                f"Contradictory transaction state: transaction '{ctx_id}' has both commit and abort markers on Drive."
            )

        # 2. Validate commit markers (must be unique, non-conflicting, readable JSON with status COMMITTED)
        valid_commit_markers: Dict[str, Dict[str, Any]] = {}
        for tx_id, cm_list in commit_markers.items():
            if len(cm_list) > 1:
                # Ambiguous duplicate commit markers; excluded from valid commits
                continue
            if tx_id in conflicting_txs:
                # Contradictory commit + abort; excluded from valid commits
                continue

            cm_file = cm_list[0]
            try:
                cm_raw = self.adapter.get_file_content(cm_file.file_id)
                cm_data = json.loads(cm_raw)
                if not isinstance(cm_data, dict):
                    anomalies.append(f"Malformed commit marker JSON (not an object) in '{cm_file.name}'.")
                    continue
                if cm_data.get("status") != "COMMITTED":
                    anomalies.append(f"Invalid commit marker status '{cm_data.get('status')}' in '{cm_file.name}'.")
                    continue
                if cm_data.get("tx_id") != tx_id:
                    anomalies.append(
                        f"Mismatched transaction ID in commit marker '{cm_file.name}': "
                        f"file tx_id '{tx_id}' != content tx_id '{cm_data.get('tx_id')}'."
                    )
                    continue
                valid_commit_markers[tx_id] = {
                    "file_id": cm_file.file_id,
                    "filename": cm_file.name,
                    "content": cm_data,
                    "card_id": cm_data.get("card_id"),
                    "predecessor_id": cm_data.get("predecessor_id"),
                    "pending_card_id": cm_data.get("pending_card_id"),
                }
            except Exception as e:
                anomalies.append(f"Unreadable or corrupt commit marker '{cm_file.name}': {e}")
                continue

        valid_commit_tx_ids = set(valid_commit_markers.keys())

        # 3. Check staged files for partial transactions
        uncommitted_staged = []
        for sf in staged_files:
            m_st_tx = STAGED_TX_RE.match(sf.name)
            m_st_f = STAGED_FILE_RE.match(sf.name)
            st_tx = m_st_tx.group(1) if m_st_tx else (m_st_f.group(1) if m_st_f else None)
            if st_tx and st_tx in valid_commit_tx_ids:
                # Leftover staged file from an already committed transaction
                anomalies.append(
                    f"Leftover uncleaned staged file '{sf.name}' from committed transaction '{st_tx}' on Drive."
                )
            else:
                uncommitted_staged.append(sf.name)
                anomalies.append(
                    f"Incomplete/partial transaction artifact '{sf.name}' on Drive without committed receipt."
                )

        # 4. Parse cards and detect duplicates
        parsed_cards: Dict[str, ReconstructedCardInfo] = {}

        for cid, flist in card_files.items():
            if len(flist) > 1:
                anomalies.append(
                    f"Duplicate file conflict: {len(flist)} files named '{cid}.md' exist on Drive."
                )
            target_f = flist[0]
            try:
                raw_content = self.adapter.get_file_content(target_f.file_id)
            except Exception as e:
                anomalies.append(f"Unreadable card file '{target_f.name}' on Drive: {e}")
                continue

            c_hash = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()

            try:
                card = MemoryCard.parse_markdown(raw_content)
            except Exception as e:
                anomalies.append(f"Card markdown header corruption in '{target_f.name}': {e}")
                continue

            if card.id != cid:
                anomalies.append(
                    f"Mismatched card ID: file '{target_f.name}' contains embedded card id '{card.id}'."
                )

            card_info = ReconstructedCardInfo(
                card=card,
                file_id=target_f.file_id,
                filename=target_f.name,
                sha256=c_hash,
                has_duplicate_files=len(flist) > 1,
            )

            # Check event log correlation
            if cid in event_files:
                ev_f = event_files[cid][0]
                card_info.has_event_log = True
                card_info.event_log_file_id = ev_f.file_id
                try:
                    ev_raw = self.adapter.get_file_content(ev_f.file_id)
                    lines = [ln.strip() for ln in ev_raw.splitlines() if ln.strip()]
                    card_info.event_count = len(lines)
                    parsed_events = []
                    for ln in lines:
                        try:
                            parsed_events.append(json.loads(ln))
                        except Exception as pe:
                            anom = f"Malformed event log JSON line in '{ev_f.name}': {pe}"
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)

                    if parsed_events:
                        last_ev = parsed_events[-1]
                        card_info.latest_event_tx_id = last_ev.get("tx_id")
                        ev_sha = last_ev.get("sha256")
                        if ev_sha and ev_sha == c_hash:
                            card_info.is_hash_verified = True
                        else:
                            anom = f"Hash divergence on '{cid}.md': Drive card sha256:{c_hash} != event log sha256:{ev_sha}."
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)

                        # Check commit marker for event tx
                        if card_info.latest_event_tx_id in valid_commit_markers:
                            cm_info = valid_commit_markers[card_info.latest_event_tx_id]
                            card_info.has_commit_marker = True
                            card_info.commit_marker_file_id = cm_info["file_id"]
                            cm_cids = {
                                cm_info.get("card_id"),
                                cm_info.get("predecessor_id"),
                                cm_info.get("pending_card_id"),
                            } - {None}
                            if cm_cids and cid not in cm_cids:
                                anom = (
                                    f"Commit marker '{cm_info['filename']}' references cards {sorted(list(cm_cids))} "
                                    f"which does not include event log card '{cid}'."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                        else:
                            anom = f"Missing valid, unique, non-conflicting commit marker for transaction '{card_info.latest_event_tx_id}' on card '{cid}'."
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)

                        # Derive creation revision only from explicit creation event bound to valid commit marker
                        creation_ev = None
                        for ev in parsed_events:
                            if ev.get("card_id") == cid and ev.get("action") in ("create", "supersede"):
                                creation_ev = ev
                                break

                        # Strictly require matching unique non-conflicting commit marker content and
                        # creation event/card ID/action/revision. Remove any non-creation fallback.
                        if creation_ev:
                            c_tx = creation_ev.get("tx_id")
                            c_rev = creation_ev.get("revision")
                            c_act = creation_ev.get("action")
                            if not c_tx or c_tx not in valid_commit_markers:
                                anom = (
                                    f"Creation event for card '{cid}' references transaction '{c_tx}' "
                                    "which lacks a valid, unique, non-conflicting commit marker; "
                                    "creation revision lower bound remains unknown."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                            else:
                                cm_meta = valid_commit_markers[c_tx]
                                cm_cid = cm_meta.get("card_id")
                                if cm_cid and cm_cid != cid:
                                    anom = (
                                        f"Creation transaction '{c_tx}' commit marker content card_id '{cm_cid}' "
                                        f"mismatches event card_id '{cid}'; linkage rejected, lower bound unknown."
                                    )
                                    card_info.anomalies.append(anom)
                                    anomalies.append(anom)
                                elif not isinstance(c_rev, int) or c_rev < 1:
                                    anom = (
                                        f"Creation event for card '{cid}' has invalid revision '{c_rev}'; "
                                        "lower bound remains unknown."
                                    )
                                    card_info.anomalies.append(anom)
                                    anomalies.append(anom)
                                else:
                                    card_info.creation_revision = c_rev
                                    card_info.is_creation_verified = True
                                    card_info.creation_evidence_note = (
                                        f"Self-reported, unkeyed event observation: action '{c_act}', revision {c_rev}, "
                                        f"linked to unique commit marker '{cm_meta['filename']}'; not cryptographically authenticated."
                                    )
                        else:
                            anom = (
                                f"No explicit creation event ('create' or 'supersede') found in event log for card '{cid}'; "
                                "creation revision lower bound is unknown."
                            )
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)
                except Exception as e:
                    anom = f"Unreadable event log '{ev_f.name}': {e}"
                    card_info.anomalies.append(anom)
                    anomalies.append(anom)
            else:
                anom = f"Missing event log for card '{cid}.md' on Drive."
                card_info.anomalies.append(anom)
                anomalies.append(anom)

            # Process history revision artifacts
            if cid in history_files:
                h_by_rev: Dict[int, List[Tuple[str, DriveFileInfo]]] = {}
                for rev, h_hash, hf in history_files[cid]:
                    h_by_rev.setdefault(rev, []).append((h_hash, hf))

                for rev, h_list in h_by_rev.items():
                    if len(h_list) > 1:
                        anom = f"Duplicate history archive conflict: {len(h_list)} files for card '{cid}' revision {rev}."
                        card_info.anomalies.append(anom)
                        anomalies.append(anom)
                    h_hash, hf = h_list[0]
                    try:
                        h_raw = self.adapter.get_file_content(hf.file_id)
                        actual_h_hash = hashlib.sha256(h_raw.encode("utf-8")).hexdigest()

                        archive_status = "HASH_MATCHED_ARCHIVE"
                        is_hash_verified = True

                        if len(h_hash) < 64:
                            anom = (
                                f"Insecure truncated hash in history filename '{hf.name}': only {len(h_hash)} chars. "
                                "Prefix match is an unkeyed observation only, cannot verify full content integrity."
                            )
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)
                            is_hash_verified = False
                            archive_status = "UNVERIFIED_PREFIX_ONLY"
                        elif actual_h_hash != h_hash:
                            anom = f"Hash divergence on history file '{hf.name}': content sha256:{actual_h_hash} != expected sha256:{h_hash}."
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)
                            is_hash_verified = False
                            archive_status = "CORRUPTED"

                        try:
                            h_past_card = MemoryCard.parse_markdown(h_raw)
                            # Check embedded card ID against filename
                            if h_past_card.id != cid:
                                anom = (
                                    f"Mismatched archive card ID in '{hf.name}': "
                                    f"embedded card id '{h_past_card.id}' != filename id '{cid}'."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                                is_hash_verified = False
                                archive_status = "CORRUPTED"

                            # Check embedded revision against filename
                            if h_past_card.revision != rev:
                                anom = (
                                    f"Mismatched archive revision in '{hf.name}': "
                                    f"embedded revision {h_past_card.revision} != filename revision {rev}."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                                is_hash_verified = False
                                archive_status = "CORRUPTED"

                            card_info.history_revisions[rev] = {
                                "revision": rev,
                                "file_id": hf.file_id,
                                "filename": hf.name,
                                "sha256": actual_h_hash,
                                "is_hash_verified": is_hash_verified,
                                "archive_status": archive_status,
                                "summary": h_past_card.summary,
                                "decision": h_past_card.decision,
                                "status": h_past_card.status.value,
                                "exact_content": h_raw,
                                "disclaimer": (
                                    "Archive content matches unkeyed filename hash; external modification remains possible. "
                                    "SHA-256 is an integrity observation, not authentication or guaranteed immutability."
                                ),
                            }
                        except Exception as parse_err:
                            anom = f"Unparseable history card markdown in '{hf.name}': {parse_err}"
                            card_info.anomalies.append(anom)
                            anomalies.append(anom)
                    except Exception as e:
                        anom = f"Unreadable history file '{hf.name}': {e}"
                        card_info.anomalies.append(anom)
                        anomalies.append(anom)

            # Check card revision validity and DOS bounds
            if not isinstance(card.revision, int) or card.revision < 1:
                anom = f"Invalid card revision '{card.revision}' in '{target_f.name}': must be a positive integer."
                card_info.anomalies.append(anom)
                anomalies.append(anom)
            elif card.revision > MAX_ALLOWED_REVISION:
                anom = (
                    f"Excessive untrusted revision {card.revision} on card '{cid}' exceeds safe limit {MAX_ALLOWED_REVISION}; "
                    "flagged to prevent denial of service."
                )
                card_info.anomalies.append(anom)
                anomalies.append(anom)
            else:
                # Check for missing history archives
                if card_info.is_creation_verified and card_info.creation_revision is not None:
                    if card.revision > card_info.creation_revision:
                        for r in range(card_info.creation_revision, card.revision):
                            if r not in card_info.history_revisions:
                                anom = (
                                    f"Missing history archive on Drive: card '{cid}' is at revision {card.revision} "
                                    f"with verified creation at revision {card_info.creation_revision}, "
                                    f"but prior revision {r} artifact is absent."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                else:
                    # Creation revision unverified; mark lower bound unknown, check intermediate holes only
                    if card_info.history_revisions:
                        min_obs = min(card_info.history_revisions.keys())
                        for r in range(min_obs, card.revision):
                            if r not in card_info.history_revisions:
                                anom = (
                                    f"Missing intermediate history archive on Drive: card '{cid}' has observed revision {min_obs} "
                                    f"and current revision {card.revision}, but intermediate revision {r} artifact is absent."
                                )
                                card_info.anomalies.append(anom)
                                anomalies.append(anom)
                    elif card.revision > 1:
                        anom = (
                            f"Card '{cid}' is at revision {card.revision} with no history archives and unverified creation event; "
                            "historical lower bound is unknown."
                        )
                        card_info.anomalies.append(anom)
                        anomalies.append(anom)

            parsed_cards[cid] = card_info

        # 5. Check supersession relationships
        for cid, cinfo in parsed_cards.items():
            card = cinfo.card
            if card.supersedes:
                pred_id = card.supersedes
                if pred_id not in parsed_cards:
                    anomalies.append(
                        f"Dangling predecessor link: card '{cid}' supersedes '{pred_id}' which does not exist on Drive."
                    )
                else:
                    pred_card = parsed_cards[pred_id].card
                    if pred_card.status != CardStatus.SUPERSEDED:
                        anomalies.append(
                            f"Contradictory card status: card '{pred_id}' superseded by '{cid}' but status is '{pred_card.status}'."
                        )
                    if pred_card.superseded_by != cid:
                        anomalies.append(
                            f"Mismatched successor link: card '{pred_id}' superseded_by is '{pred_card.superseded_by}', expected '{cid}'."
                        )

        # 6. Determine completeness status
        if not anomalies and not uncommitted_staged:
            completeness = "NO_ANOMALIES_OBSERVED_COMPLETENESS_UNKNOWN"
        elif any(
            "Duplicate file conflict" in a
            or "corruption" in a
            or "Hash divergence" in a
            or "Contradictory" in a
            or "Mismatched" in a
            for a in anomalies
        ):
            completeness = "CORRUPTED_OR_AMBIGUOUS"
        else:
            completeness = "PARTIAL_OR_INCONSISTENT"

        # 7. Partition active vs superseded cards
        active_dict = {}
        superseded_dict = {}
        pending_resolution_dict = {}
        resolved_dict = {}
        non_active_dict = {}
        for cid, cinfo in parsed_cards.items():
            c = cinfo.card
            cdict = {
                "id": c.id,
                "title": c.title,
                "summary": c.summary,
                "decision": c.decision,
                "reason": c.reason,
                "tags": c.tags,
                "status": c.status.value,
                "revision": c.revision,
                "supersedes": c.supersedes,
                "superseded_by": c.superseded_by,
                "sha256": cinfo.sha256,
                "is_hash_verified": cinfo.is_hash_verified,
                "has_commit_marker": cinfo.has_commit_marker,
                "source_refs": [s.to_dict() for s in c.source_refs],
                "created_at": c.created_at,
                "updated_at": c.updated_at,
            }
            if c.status == CardStatus.ACTIVE:
                active_dict[cid] = cdict
            else:
                non_active_dict[cid] = cdict
                if c.status == CardStatus.SUPERSEDED:
                    superseded_dict[cid] = cdict
                elif c.status == CardStatus.PENDING_RESOLUTION:
                    pending_resolution_dict[cid] = cdict
                elif c.status == CardStatus.RESOLVED:
                    resolved_dict[cid] = cdict

        return ReconstructedMemoryView(
            status="INFERRED_READ_ONLY",
            completeness=completeness,
            is_safe_for_writes=False,  # Strict invariant
            total_files_on_drive=len(all_files),
            active_cards=active_dict,
            superseded_cards=superseded_dict,
            pending_resolution_cards=pending_resolution_dict,
            resolved_cards=resolved_dict,
            non_active_cards=non_active_dict,
            all_cards=parsed_cards,
            committed_transactions=sorted(list(valid_commit_tx_ids)),
            uncommitted_staged_files=uncommitted_staged,
            anomalies_and_uncertainties=anomalies,
            reconstructed_at=datetime.now(timezone.utc).isoformat(),
        )

    def search(self, query: str) -> Dict[str, Any]:
        """Perform multi-token search over reconstructed active memory cards.

        Fails closed on CORRUPTED_OR_AMBIGUOUS or PARTIAL_OR_INCONSISTENT Drive state:
        active factual answers are strictly refused when artifacts are uncommitted,
        staged, missing receipts, tampered, divergent, conflicting, or duplicate.
        """
        view = self.reconstruct()
        tokens = [t.lower() for t in query.strip().split() if t]
        if not tokens:
            return {
                "query": query,
                "completeness": view.completeness,
                "total_matches": 0,
                "matches": [],
                "disclaimer": "Empty query returned zero matches.",
            }

        # FAIL CLOSED: If the Drive state is ambiguous, corrupted, partial, or inconsistent, refuse active recall
        if view.completeness in ("CORRUPTED_OR_AMBIGUOUS", "PARTIAL_OR_INCONSISTENT"):
            anom_list = "\n".join([f"- {a}" for a in view.anomalies_and_uncertainties[:10]])
            direct_answer = (
                f"[SEARCH REFUSED: {view.completeness.replace('_', ' ')} DRIVE STATE]\n"
                f"Observed-check status: {view.completeness}.\n"
                f"Active factual answers cannot be safely served because Google Drive artifacts contain "
                f"inconsistencies, missing event logs or commit markers, uncommitted staged files, "
                f"data corruption, content hash divergence, conflicting markers, or duplicate files.\n\n"
                f"Detected Anomalies:\n{anom_list}"
            )
            return {
                "query": query,
                "completeness": view.completeness,
                "total_matches": 0,
                "matches": [],
                "direct_answer": direct_answer,
                "refusal_reason": f"{view.completeness}_STATE",
                "anomalies": view.anomalies_and_uncertainties,
                "reconstructed_view": view.to_dict(),
            }

        matches = []
        for cid, card_data in view.active_cards.items():
            cinfo = view.all_cards.get(cid)
            # Exclude card if it has individual anomalies or hash verification failed
            if cinfo and cinfo.anomalies:
                continue
            if not card_data.get("is_hash_verified", False):
                continue
            if not card_data.get("has_commit_marker", False):
                continue

            search_text = (
                f"{card_data.get('title', '')} "
                f"{card_data.get('summary', '')} "
                f"{card_data.get('decision', '')} "
                f"{' '.join(card_data.get('tags', []))}"
            ).lower()

            if all(tok in search_text for tok in tokens):
                matches.append(card_data)

        # Synthesize clear answer
        if not matches:
            direct_answer = (
                f"No active reconstructed memory records found matching '{query}'. "
                f"Observed-check status: {view.completeness}. Not found does not prove absence; completeness and freshness are unknown."
            )
        else:
            lines = [
                f"[INFERRED READ-ONLY VIEW FROM DRIVE — WRITE MUTATIONS REMAIN DISABLED]",
                f"Observed-check status: {view.completeness}. Completeness and freshness are unknown.",
                f"Found {len(matches)} active reconstructed record(s) matching '{query}':",
            ]
            for m in matches:
                src_txt = ", ".join([f"{s.get('ref_id', '')} ({s.get('origin', '')}; verification: {s.get('verification_state', 'unknown')})" for s in m.get("source_refs", [])])
                lines.append(f"\n- **{m['title']}** (ID: {m['id']}, Rev: {m['revision']}):")
                lines.append(f"  Summary: {m['summary']}")
                if m.get("decision"):
                    lines.append(f"  Decision / Commitment: {m['decision']}")
                lines.append(f"  Source: {src_txt}")
                if m.get("supersedes"):
                    lines.append(f"  Correction History: Supersedes earlier card '{m['supersedes']}'")
            direct_answer = "\n".join(lines)

        return {
            "query": query,
            "completeness": view.completeness,
            "total_matches": len(matches),
            "matches": matches,
            "direct_answer": direct_answer,
            "reconstructed_view": view.to_dict(),
        }

    def get_card_history(self, card_id: str) -> Dict[str, Any]:
        """Read full traceable history from reconstructed memory view without local state."""
        view = self.reconstruct()
        if card_id not in view.all_cards:
            return {
                "card_id": card_id,
                "found": False,
                "revisions": [],
                "disclaimer": f"Card '{card_id}' not found on Drive.",
            }

        cinfo = view.all_cards[card_id]
        card = cinfo.card

        if not isinstance(card.revision, int) or card.revision < 1 or card.revision > MAX_ALLOWED_REVISION:
            return {
                "card_id": card_id,
                "found": True,
                "current_revision": card.revision,
                "error": f"Card revision '{card.revision}' is invalid or exceeds maximum safe limit {MAX_ALLOWED_REVISION}.",
                "revisions": [],
                "disclaimer": "History enumeration refused for invalid or unbounded revision to prevent denial of service.",
            }

        all_revs = set(cinfo.history_revisions.keys())
        all_revs.add(card.revision)

        lower_bound_disclaimer = None
        if cinfo.is_creation_verified and cinfo.creation_revision is not None:
            min_rev = cinfo.creation_revision
            lower_bound_disclaimer = (
                f"Observed lower bound revision {min_rev} is derived from self-reported, unkeyed event log "
                "linked to unique commit marker; unkeyed observation only, not cryptographically authenticated."
            )
        else:
            min_rev = min(all_revs) if all_revs else card.revision
            lower_bound_disclaimer = (
                f"Card creation revision linkage could not be established; lower bound is unknown "
                f"and anchored to lowest observed artifact revision {min_rev}. Earlier revisions prior to this bound "
                "cannot be inferred without a verified creation event."
            )

        max_rev = max(all_revs) if all_revs else card.revision

        span = max_rev - min_rev
        if span > MAX_REVISION_SPAN:
            return {
                "card_id": card_id,
                "found": True,
                "current_revision": card.revision,
                "error": f"Revision span {span} exceeds maximum allowed span {MAX_REVISION_SPAN}.",
                "revisions": [],
                "disclaimer": "History enumeration refused for unbounded revision span to prevent denial of service.",
            }

        revisions_history = []
        is_card_corrupted_or_ambiguous = (
            cinfo.has_duplicate_files
            or not cinfo.is_hash_verified
            or not cinfo.has_commit_marker
            or any("Hash divergence" in a or "Duplicate" in a or "corruption" in a for a in cinfo.anomalies)
        )
        is_trustworthy = (not is_card_corrupted_or_ambiguous and cinfo.is_hash_verified
                          and view.completeness not in ("CORRUPTED_OR_AMBIGUOUS", "PARTIAL_OR_INCONSISTENT"))
        trust_status = (
            "CONFLICT_OR_DUPLICATE"
            if cinfo.has_duplicate_files
            else ("CORRUPTED_OR_AMBIGUOUS" if not is_trustworthy else "VERIFIED_OBSERVATION")
        )

        for r in range(min_rev, max_rev + 1):
            if r == card.revision:
                if cinfo.has_duplicate_files:
                    revisions_history.append({
                        "revision": r,
                        "archive_status": "CONFLICT_OR_DUPLICATE",
                        "status": card.status.value,
                        "sha256": cinfo.sha256,
                        "is_hash_verified": False,
                        "exact_content": None,
                        "summary": None,
                        "decision": None,
                        "reason": f"Multiple conflicting files named '{card_id}.md' exist on Google Drive; head content is ambiguous and untrusted.",
                        "disclaimer": "Arbitrary duplicate file content was rejected to prevent presenting unverified conflict as current head.",
                    })
                elif is_card_corrupted_or_ambiguous:
                    revisions_history.append({
                        "revision": r,
                        "archive_status": "CORRUPTED",
                        "status": card.status.value,
                        "sha256": cinfo.sha256,
                        "is_hash_verified": False,
                        "exact_content": None,
                        "summary": None,
                        "decision": None,
                        "reason": ("Card content SHA-256 diverges from event log hash." if not cinfo.is_hash_verified
                                   else "Card integrity observations are ambiguous or commit linkage is missing."),
                        "disclaimer": "Head content was rejected because integrity or commit linkage is unverified.",
                    })
                else:
                    exact_content = self.adapter.get_file_content(cinfo.file_id)
                    if hashlib.sha256(exact_content.encode("utf-8")).hexdigest() != cinfo.sha256:
                        raise StorageInconsistentError("Current Drive card changed during history read; refusing unverified content.")
                    revisions_history.append({
                        "revision": r,
                        "archive_status": "CURRENT_HEAD",
                        "status": card.status.value,
                        "sha256": cinfo.sha256,
                        "is_hash_verified": cinfo.is_hash_verified,
                        "exact_content": exact_content,
                        "summary": card.summary,
                        "decision": card.decision,
                        "disclaimer": "Current head revision observed on Google Drive card artifact (inferred read-only view; no local snapshot).",
                    })
            elif r in cinfo.history_revisions:
                hr = cinfo.history_revisions[r]
                revisions_history.append({
                    "revision": r,
                    "archive_status": hr.get("archive_status", "HASH_MATCHED_ARCHIVE"),
                    "status": hr.get("status", "superseded"),
                    "sha256": hr["sha256"],
                    "is_hash_verified": hr.get("is_hash_verified", False),
                    "exact_content": hr.get("exact_content"),
                    "summary": hr.get("summary"),
                    "decision": hr.get("decision"),
                    "archive_filename": hr.get("filename"),
                    "disclaimer": hr.get("disclaimer"),
                })
            else:
                revisions_history.append({
                    "revision": r,
                    "archive_status": "UNAVAILABLE",
                    "status": "historical_unarchived",
                    "exact_content": None,
                    "reason": f"Exact prior content artifact for revision {r} is unavailable on Google Drive.",
                    "disclaimer": "Historical revision content is unavailable. History is not fabricated.",
                })

        result = {
            "card_id": card_id,
            "current_revision": card.revision,
            "creation_revision": cinfo.creation_revision if cinfo.is_creation_verified else None,
            "is_creation_verified": cinfo.is_creation_verified,
            "current_status": card.status.value,
            "supersedes": card.supersedes,
            "superseded_by": card.superseded_by,
            "is_trustworthy": is_trustworthy,
            "trust_status": trust_status,
            "completeness": view.completeness,
            "revisions": revisions_history,
            "total_revisions": len(revisions_history),
        }
        if lower_bound_disclaimer:
            result["lower_bound_disclaimer"] = lower_bound_disclaimer
        return result
