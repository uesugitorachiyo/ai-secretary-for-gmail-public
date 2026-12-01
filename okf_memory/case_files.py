"""Attachments the worker saved for a case (M3): list them, and read a saved PDF with page numbers.

The worker files attachments under <secretary folder>/<case>/Attachments/ and records each in the
Attachments tab (when, from whom, which mail, which file). The head agent reads them from Drive, so it can cite the file and page. A page with
no text is reported as unreadable, never guessed. Nothing here writes, shares or deletes.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .brief import _pdf_pages
from .drive_memory import FOLDER_MIME, GWSWorkspace, StorageInconsistentError, WorkspaceError
from .mail_reader import MailUnavailable

LEDGER_COLUMNS = ("case", "file_link", "source_message_id", "sender", "received_at", "sha256", "file_name", "status",
                  "sender_name", "subject", "thread_link")
LEDGER_REQUIRED = 8  # a ledger made before the sender name, subject and mail link columns still reads
ATTACH_FOLDER = "Attachments"
_FILE_ID = re.compile(r"/file/d/([A-Za-z0-9_-]{10,})|[?&]id=([A-Za-z0-9_-]{10,})")


class CaseFileError(Exception):
    """A request that the ledger or Drive cannot answer safely; reported, never guessed."""


def file_id(link):
    match = _FILE_ID.search(link or "")
    if not match:
        raise CaseFileError("The ledger link is not a Drive file link.")
    return match.group(1) or match.group(2)


class CaseFiles:
    def __init__(self, workspace, sheet_id, folder_id):
        self.ws, self.sheet_id, self.folder_id = workspace, sheet_id, folder_id

    def ledger(self):
        values = self.ws.call(("sheets", "spreadsheets", "values", "get"),
                              {"spreadsheetId": self.sheet_id, "range": "Attachments!A1:K"}).get("values", [])
        header = tuple(values[0]) if values else ()
        if len(header) < LEDGER_REQUIRED or header != LEDGER_COLUMNS[:len(header)]:
            raise StorageInconsistentError("The Attachments tab does not have the worker v2 columns.")
        return [dict(zip(LEDGER_COLUMNS, row + [""] * (len(LEDGER_COLUMNS) - len(row)))) for row in values[1:] if any(row)]

    def list(self, case):
        rows = [row for row in self.ledger() if row["case"] == case]
        return {"case": case, "files": [{key: row[key] for key in ("file_name", "status", "file_link", "received_at",
                                                                     "sender_name", "subject", "thread_link",
                                                                     "source_message_id")} for row in rows]}

    def _check_location(self, fid, case):
        """The file must sit in <secretary folder>/<case>/Attachments/; anything else is refused."""
        meta = self.ws.call(("drive", "files", "get"), {"fileId": fid, "fields": "id,name,mimeType,parents,trashed,size"})
        chain = []
        parent = (meta.get("parents") or [None])[0]
        for _ in range(2):
            folder = self.ws.call(("drive", "files", "get"), {"fileId": parent, "fields": "id,name,mimeType,parents"})
            if folder.get("mimeType") != FOLDER_MIME:
                break
            chain.append(folder)
            parent = (folder.get("parents") or [None])[0]
        if (meta.get("trashed") or len(chain) != 2 or chain[0].get("name") != ATTACH_FOLDER
                or chain[1].get("name") != case or self.folder_id not in (chain[1].get("parents") or [])):
            raise CaseFileError("The saved file is not in this case's attachments folder.")
        return meta

    def read(self, case, name, *, download=None):
        rows = [row for row in self.ledger() if row["case"] == case and row["file_name"] == name
                and row["status"] in ("saved", "duplicate")]
        links = {row["file_link"] for row in rows}
        if not rows:
            raise CaseFileError(f"No saved file named {name} in case {case}.")
        if len(links) != 1:
            raise CaseFileError(f"More than one saved file is named {name} in case {case}; name the source message.")
        fid = file_id(links.pop())
        meta = self._check_location(fid, case)
        if meta.get("mimeType") != "application/pdf":
            return {"case": case, "file_name": name, "drive_name": meta.get("name"), "pages": None,
                    "issue": "Only PDF text is read here; open other types from the link."}
        data = (download or self._download)(fid)
        pages = _pdf_pages(data)
        return {"case": case, "file_name": name, "drive_name": meta.get("name"), "file_link": rows[0]["file_link"],
                "sources": sorted({row["source_message_id"] for row in rows}),
                "pages": [{"page": n, "text": text.strip() or None, "readable": bool(text.strip())}
                          for n, text in enumerate(pages, 1)]}

    def _download(self, fid):
        with tempfile.TemporaryDirectory(prefix="okf-case-file-") as folder:
            target = Path(folder) / "file"
            # GWS CLI accepts only a relative output path, so it runs inside the temporary folder.
            cmd = self.ws.command(("drive", "files", "get"), {"fileId": fid, "alt": "media"}) + ["--output", target.name]
            env = dict(os.environ)
            if self.ws.config_dir:
                env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = str(self.ws.config_dir)
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env, cwd=folder)
            if done.returncode != 0 or not target.exists():
                raise WorkspaceError(None, "The saved file could not be downloaded.")
            return target.read_bytes()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--docs-config", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="the saved attachments of one case")
    listing.add_argument("--case", required=True)
    reading = commands.add_parser("read", help="the text of one saved PDF, page by page")
    reading.add_argument("--case", required=True)
    reading.add_argument("--file", required=True, help="the original file name from the ledger")
    args = parser.parse_args(argv)
    try:
        config = json.loads(args.docs_config.read_text(encoding="utf-8"))
        files = CaseFiles(GWSWorkspace(config["gws_config_dir"]), config["sheet_id"], config["folder_id"])
        result = files.list(args.case) if args.command == "list" else files.read(args.case, args.file)
    except (CaseFileError, StorageInconsistentError, WorkspaceError, MailUnavailable, OSError, KeyError, ValueError) as error:
        print(f"Case files: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
