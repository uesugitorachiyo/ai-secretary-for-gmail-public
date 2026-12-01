"""Google Docs case cards and OKF index rows in the secretary folder (M2).

The worker creates the secretary folder and its spreadsheet. The head agent keeps one Google Doc
named "Card" per case in a subfolder named by the case ID, and fills the card columns of the
case's Index row. The card Doc shows a plain summary above a machine block that holds the
same card the local Markdown store keeps. Every read regenerates the whole Doc from the machine
block; any difference means an edit made outside the head agent, and the card is refused.
"""

import json
import os
import re
import subprocess
from types import SimpleNamespace

from .brief import _action_id
from .drive_adapter import escape_drive_query_string
from .models import ConcurrentWriterLockError, MemoryCard, StorageInconsistentError


DOC_MIME = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"
CARD_NAME = "Card"
BLOCK_BEGIN = "----- OKF machine block: written by the head agent, do not edit -----"
BLOCK_END = "----- end of OKF machine block -----"
INDEX_TAB = "Index"
INDEX_COLUMNS = ("case_id", "label", "routing_description", "card_link", "card_updated_at", "mail_checked_through")

# The only Workspace methods this module may call. Nothing sends, shares, trashes or deletes.
ALLOWED_METHODS = frozenset({
    ("drive", "files", "list"),
    ("drive", "files", "get"),
    ("drive", "files", "create"),
    ("drive", "revisions", "list"),
    ("docs", "documents", "get"),
    ("docs", "documents", "batchUpdate"),
    ("sheets", "spreadsheets", "get"),  # sheet titles for the writer fence
    ("sheets", "spreadsheets", "values", "get"),
    ("sheets", "spreadsheets", "values", "update"),
    ("sheets", "spreadsheets", "values", "append"),  # ToDo rows or commands, after the last row
})

_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
_CASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_STATES = {"our_reply": "Reply owed by us", "waiting_on_other": "Waiting on the other party",
           "closed": "Closed", "review": "Needs review"}


class WorkspaceError(Exception):
    def __init__(self, code, message):
        super().__init__(f"Workspace API error {code}: {message}")
        self.code = code


class CardEditedOutside(StorageInconsistentError):
    """The card Doc no longer matches what the head agent last wrote."""


class CardWriteConflict(ConcurrentWriterLockError):
    """The card Doc changed after this process read it."""


class GWSWorkspace:
    """Runs allow-listed Google Workspace API methods through GWS CLI."""

    allowed_methods = ALLOWED_METHODS

    def __init__(self, config_dir=None, *, binary="gws", runner=subprocess.run, timeout=60):
        self.config_dir = config_dir
        self.binary = binary
        self.runner = runner
        self.timeout = timeout

    def command(self, method, params, body=None):
        if tuple(method) not in self.allowed_methods:
            raise PermissionError(f"Workspace method not allowed: {'.'.join(method)}")
        cmd = [self.binary, *method, "--params", json.dumps(params, separators=(",", ":"))]
        if body is not None:
            cmd += ["--json", json.dumps(body, separators=(",", ":"), ensure_ascii=False)]
        return cmd

    def call(self, method, params, body=None):
        cmd = self.command(method, params, body)
        env = dict(os.environ)
        if self.config_dir:
            env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = str(self.config_dir)
        done = self.runner(cmd, capture_output=True, text=True, timeout=self.timeout, env=env)
        out = done.stdout or ""
        start = out.find("{")
        try:
            # GWS CLI may print an "error[api]: ..." line after the JSON body.
            data = json.JSONDecoder().raw_decode(out[start:])[0] if start >= 0 else None
        except ValueError:
            data = None
        if isinstance(data, dict) and "error" in data:
            error = data["error"] if isinstance(data["error"], dict) else {}
            raise WorkspaceError(error.get("code"), error.get("message", "unknown error"))
        if done.returncode != 0 or not isinstance(data, dict):
            raise WorkspaceError(None, "GWS CLI returned no readable result.")
        return data


def _check_id(value, what):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"Invalid {what}.")
    return value


def doc_text(document):
    """Plain text of a Docs API document, without the final paragraph mark."""
    parts = []
    for element in document.get("body", {}).get("content", []):
        for item in element.get("paragraph", {}).get("elements", []):
            parts.append(item.get("textRun", {}).get("content", ""))
    text = "".join(parts)
    return text[:-1] if text.endswith("\n") else text


def _body_end(document):
    content = document.get("body", {}).get("content", [])
    return content[-1]["endIndex"] if content else 1


def render_document(card, account):
    """The full card Doc text: a readable summary, then the machine block."""
    data = json.loads(card.body_markdown)
    state, messages = data["state"], data["messages"]
    dates = {ref.ref_id: ref.date for ref in card.source_refs}
    ids = SimpleNamespace(account=account)

    def sources(refs):
        return "; ".join(f"{ref} {messages.get(ref, {}).get('url', '')}".strip() for ref in refs)

    lines = [f"{card.title} — case card", "",
             f"Case ID: {card.id}",
             f"Mail checked through: {card.verified_at}",
             f"Card revision: {card.revision}, updated {card.updated_at}",
             "This card is a checkpoint. Check case mail newer than the time above before answering.", ""]
    actions = sorted(state["actions"], key=lambda a: (a["state"] == "closed", a.get("due_at") or "~",
                                                      a["opening_id"], a["slot"]))
    for title, wanted in (("Open requests", lambda a: a["state"] != "closed"),
                          ("Closed requests", lambda a: a["state"] == "closed")):
        rows = [a for a in actions if wanted(a)]
        lines.append(title)
        if not rows:
            lines.append("- None")
        for a in rows:
            due = f", due {a['due_at']}" if a.get("due_at") else ""
            request = _action_id(ids, card.id, a["opening_id"], a["slot"])
            lines.append(f"- {_STATES.get(a['state'], a['state'])}{due}: {a['action']}")
            lines.append(f"  Request ID {request}. Sources: {sources(a['sources'])}")
        lines.append("")
    lines.append("Corrections")
    if not state["corrections"]:
        lines.append("- None")
    for c in state["corrections"]:
        lines.append(f"- {c['previous_value']} → {c['current_value']} "
                     f"(message {c['previous_id']} corrected by {c['correction_id']})")
    lines += ["", "Sources"]
    for ref in sorted(messages, key=lambda r: (dates.get(r) or "", r)):
        lines.append(f"- {ref}, {dates.get(ref) or 'date unknown'}, {messages[ref].get('direction')}: "
                     f"{messages[ref].get('url', '')}")
    lines += ["", "History"]
    for entry in data["prior_revisions"]:
        lines.append(f"- Revision {entry['revision']}, mail checked through {entry['verified_through']}")
    lines.append(f"- Revision {card.revision}, mail checked through {card.verified_at} (current)")
    lines += ["", BLOCK_BEGIN, card.render_markdown().rstrip("\n"), BLOCK_END]
    return "\n".join(lines)


def parse_document(text, account):
    """Return the card in a Doc, or raise CardEditedOutside when the Doc was changed by hand."""
    begin, end = text.find(BLOCK_BEGIN + "\n"), text.rfind("\n" + BLOCK_END)
    if begin < 0 or end < begin:
        raise CardEditedOutside("The card's machine block is missing or damaged.")
    try:
        card = MemoryCard.parse_markdown(text[begin + len(BLOCK_BEGIN) + 1:end])
        expected = render_document(card, account)
    except (ValueError, KeyError, TypeError) as error:
        raise CardEditedOutside("The card's machine block cannot be read.") from error
    if text != expected:
        raise CardEditedOutside("The card text differs from what the head agent wrote.")
    return card


class DocsCardStore:
    """Card storage for case_card.refresh_case, backed by Google Docs in the secretary folder.

    Concurrency uses the Docs revision ID instead of a lock file: a write must name the
    revision this process read, so another writer's change is never overwritten.
    """

    def __init__(self, workspace, folder_id, sheet_id, account):
        self.workspace = workspace
        self.folder_id = _check_id(folder_id, "secretary folder ID")
        self.sheet_id = _check_id(sheet_id, "secretary spreadsheet ID")
        self.account = account
        self._read_revisions = {}
        self.calls = 0

    def _call(self, method, params, body=None):
        self.calls += 1
        return self.workspace.call(method, params, body)

    # Drive lookup, always scoped to the secretary folder.
    def _child(self, parent, name, mime):
        query = (f"'{_check_id(parent, 'folder ID')}' in parents and name = '{escape_drive_query_string(name)}' "
                 f"and mimeType = '{mime}' and trashed = false")
        found = self._call(("drive", "files", "list"), {
            "q": query, "fields": "files(id,name,mimeType,parents,webViewLink)", "pageSize": 10,
            "spaces": "drive"}).get("files", [])
        found = [f for f in found if parent in f.get("parents", []) and f.get("mimeType") == mime]
        if len(found) > 1:
            raise StorageInconsistentError(f"More than one '{name}' item exists; resolve the duplicates in Drive.")
        return found[0] if found else None

    def _card_file(self, case):
        folder = self._child(self.folder_id, self._case_id(case), FOLDER_MIME)
        return folder, (self._child(folder["id"], CARD_NAME, DOC_MIME) if folder else None)

    @staticmethod
    def _case_id(case):
        if not isinstance(case, str) or not _CASE.fullmatch(case):
            raise ValueError("Invalid case ID.")
        return case

    # The storage interface used by case_card.
    def acquire_lock(self, holder="agent"):
        self._read_revisions.clear()

    def release_lock(self, force=False):
        self._read_revisions.clear()

    def card_exists(self, case):
        return self._card_file(case)[1] is not None

    def read_card(self, case):
        _, file = self._card_file(case)
        if file is None:
            raise FileNotFoundError(f"Card {case} not found in the secretary folder.")
        document = self._call(("docs", "documents", "get"), {"documentId": _check_id(file["id"], "card ID")})
        try:
            card = parse_document(doc_text(document), self.account)
        except CardEditedOutside as error:
            updated = self._index_row(case)[1].get("card_updated_at") or "unknown"
            raise CardEditedOutside(
                f"{error} Card {case} was not used. Restore the version written at {updated} "
                f"from the Doc's version history, or rebuild the card from mail.") from None
        if card.id != case:
            raise CardEditedOutside(f"The Doc in folder {case} holds card {card.id}.")
        self._read_revisions[case] = document["revisionId"]
        return card

    def write_card(self, card):
        case = self._case_id(card.id)
        row_number, _ = self._index_row(case)  # checked before any write
        text = render_document(card, self.account)
        folder, file = self._card_file(case)
        if file is None:
            if case in self._read_revisions:
                raise CardWriteConflict(f"Card {case} disappeared after it was read.")
            if folder is None:
                # The worker makes one folder per Index case and saves the case's attachments in it. Under its
                # drive.file permission it cannot see a folder made here, so a folder made here would become a
                # second folder of the same name.
                raise StorageInconsistentError(
                    f"Case {case} has no folder in the secretary folder yet. The worker makes one for every "
                    f"Index case on its next run (every 10 minutes); try again after that.")
            file = self._call(("drive", "files", "create"), {"fields": "id,webViewLink"},
                              {"name": CARD_NAME, "mimeType": DOC_MIME, "parents": [_check_id(folder["id"], "folder ID")]})
            document = self._call(("docs", "documents", "get"), {"documentId": _check_id(file["id"], "card ID")})
        else:
            revision = self._read_revisions.get(case)
            if revision is None:
                raise CardWriteConflict(f"Card {case} must be read before it is replaced.")
            # The end index comes from a fresh read; the revision check below still guards the write.
            document = self._call(("docs", "documents", "get"), {"documentId": _check_id(file["id"], "card ID")})
            if document["revisionId"] != revision:
                raise CardWriteConflict(f"Card {case} changed after it was read.")
        requests = []
        end = _body_end(document)
        if end > 2:
            requests.append({"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end - 1}}})
        requests.append({"insertText": {"location": {"index": 1}, "text": text}})
        try:
            self._call(("docs", "documents", "batchUpdate"), {"documentId": file["id"]},
                       {"requests": requests, "writeControl": {"requiredRevisionId": document["revisionId"]}})
        except WorkspaceError as error:
            if error.code in (400, 409) and "revision" in str(error).lower():
                raise CardWriteConflict(f"Card {case} changed after it was read.") from error
            raise
        written = self._call(("docs", "documents", "get"), {"documentId": file["id"]})
        if doc_text(written) != text:
            raise StorageInconsistentError(f"Card {case} did not read back as written.")
        self._read_revisions[case] = written["revisionId"]
        link = file.get("webViewLink") or f"https://docs.google.com/document/d/{file['id']}/edit"
        self._call(("sheets", "spreadsheets", "values", "update"), {
            "spreadsheetId": self.sheet_id, "range": f"{INDEX_TAB}!D{row_number}:F{row_number}",
            "valueInputOption": "RAW"}, {"values": [[link, card.updated_at, card.verified_at]]})

    # The OKF index lives in the worker's Index tab.
    def read_index(self):
        values = self._call(("sheets", "spreadsheets", "values", "get"), {
            "spreadsheetId": self.sheet_id, "range": f"{INDEX_TAB}!A1:F"}).get("values", [])
        if not values or tuple(values[0][:len(INDEX_COLUMNS)]) != INDEX_COLUMNS:
            raise StorageInconsistentError("The Index tab header is not the expected one.")
        rows = []
        for number, raw in enumerate(values[1:], start=2):
            raw = list(raw) + [""] * (len(INDEX_COLUMNS) - len(raw))
            rows.append((number, dict(zip(INDEX_COLUMNS, raw))))
        return rows

    def _index_row(self, case):
        matches = [(n, row) for n, row in self.read_index() if row["case_id"] == case]
        if len(matches) != 1:
            raise StorageInconsistentError(
                f"Case {case} needs exactly one Index row; found {len(matches)}. Register the case first.")
        return matches[0]
