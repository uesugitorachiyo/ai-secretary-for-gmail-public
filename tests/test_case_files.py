"""Saved case attachments (M3): ledger listing and page-cited PDF reads, against a simulated Drive and Sheets."""

import unittest
from unittest.mock import patch

from okf_memory import case_files
from okf_memory.case_files import LEDGER_COLUMNS, CaseFileError, CaseFiles
from okf_memory.drive_memory import FOLDER_MIME, StorageInconsistentError

SHEET, ROOT = "sheet000001", "rootFolder01"
LINK = "https://drive.google.com/file/d/{}/view?usp=drivesdk"


class FakeDrive:
    def __init__(self):
        self.items = {
            ROOT: {"id": ROOT, "name": "Claude Secretary", "mimeType": FOLDER_MIME, "parents": ["myDrive0001"]},
            # <secretary>/<case>/Attachments, made by the worker; the case card sits in <secretary>/<case>.
            "pineCase0001": {"id": "pineCase0001", "name": "pine", "mimeType": FOLDER_MIME, "parents": [ROOT]},
            "pineFolder01": {"id": "pineFolder01", "name": "Attachments", "mimeType": FOLDER_MIME, "parents": ["pineCase0001"]},
            "mapleCase001": {"id": "mapleCase001", "name": "maple", "mimeType": FOLDER_MIME, "parents": [ROOT]},
            "quoteFile001": {"id": "quoteFile001", "name": "2026-11-22_quote.pdf", "mimeType": "application/pdf",
                             "parents": ["pineFolder01"], "trashed": False},
            "photoFile001": {"id": "photoFile001", "name": "2026-11-22_photo.jpg", "mimeType": "image/jpeg",
                             "parents": ["pineFolder01"], "trashed": False},
            "strayFile001": {"id": "strayFile001", "name": "quote.pdf", "mimeType": "application/pdf",
                             "parents": ["mapleCase001"], "trashed": False},
        }
        self.ledger = [list(LEDGER_COLUMNS),
                       ["pine", LINK.format("quoteFile001"), "m1", "s@x.test", "t1", "h1", "quote.pdf", "saved",
                        "Sam", "Quotation", "https://mail.example.test/t1"],
                       ["pine", LINK.format("quoteFile001"), "m2", "s@x.test", "t2", "h1", "quote.pdf", "duplicate"],
                       ["pine", "", "m3", "s@x.test", "t3", "", "files.zip", "skipped: type"],
                       ["pine", LINK.format("photoFile001"), "m3", "s@x.test", "t3", "h2", "photo.jpg", "saved"],
                       ["maple", LINK.format("strayFile001"), "m4", "s@x.test", "t4", "h3", "label.pdf", "saved"],
                       ["pine", "", "m5", "s@x.test", "t5", "", "late.pdf", "failed"]]
        self.config_dir = None
        self.calls = []

    def call(self, method, params, body=None):
        self.calls.append(tuple(method))
        assert body is None and method in (("sheets", "spreadsheets", "values", "get"), ("drive", "files", "get")), method
        if method[0] == "sheets":
            assert params == {"spreadsheetId": SHEET, "range": "Attachments!A1:K"}
            return {"values": [list(row) for row in self.ledger]}
        return dict(self.items[params["fileId"]])


class CaseFilesTests(unittest.TestCase):
    def setUp(self):
        self.drive = FakeDrive()
        self.files = CaseFiles(self.drive, SHEET, ROOT)
        patcher = patch.object(case_files, "_pdf_pages", lambda data: ["Plan A: USD 1,200.", "  ", "Plan B: USD 950."])
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, case, name):
        return self.files.read(case, name, download=lambda fid: b"%PDF-" + fid.encode())

    def test_list_shows_every_ledger_row_of_the_case(self):
        listed = self.files.list("pine")
        self.assertEqual([(f["file_name"], f["status"]) for f in listed["files"]],
                         [("quote.pdf", "saved"), ("quote.pdf", "duplicate"), ("files.zip", "skipped: type"),
                          ("photo.jpg", "saved"), ("late.pdf", "failed")])
        self.assertEqual((listed["files"][0]["sender_name"], listed["files"][0]["subject"]), ("Sam", "Quotation"))
        self.drive.ledger = [row[:8] for row in self.drive.ledger]  # a ledger from before the mail columns
        self.assertEqual(self.files.list("pine")["files"][0]["subject"], "")

    def test_a_saved_pdf_is_read_page_by_page_with_unreadable_pages_marked(self):
        result = self.read("pine", "quote.pdf")
        self.assertEqual(result["sources"], ["m1", "m2"])
        self.assertEqual(result["drive_name"], "2026-11-22_quote.pdf")
        self.assertEqual([(p["page"], p["readable"], p["text"]) for p in result["pages"]],
                         [(1, True, "Plan A: USD 1,200."), (2, False, None), (3, True, "Plan B: USD 950.")])
        self.assertNotIn(("drive", "files", "create"), self.drive.calls)

    def test_files_outside_the_case_attachments_folder_or_trashed_are_refused(self):
        with self.assertRaisesRegex(CaseFileError, "not in this case's attachments folder"):
            self.read("maple", "label.pdf")  # sits in the case folder itself, beside the card
        self.drive.items["quoteFile001"]["trashed"] = True
        with self.assertRaises(CaseFileError):
            self.read("pine", "quote.pdf")
        self.drive.items["quoteFile001"]["trashed"] = False
        self.drive.items["pineCase0001"]["parents"] = ["elsewhere01"]
        with self.assertRaises(CaseFileError):
            self.read("pine", "quote.pdf")
        self.drive.items["pineCase0001"]["parents"] = [ROOT]
        self.drive.items["pineCase0001"]["name"] = "maple"
        with self.assertRaises(CaseFileError):
            self.read("pine", "quote.pdf")
        self.drive.items["pineCase0001"]["name"] = "pine"
        self.drive.items["pineFolder01"]["name"] = "Card"
        with self.assertRaises(CaseFileError):
            self.read("pine", "quote.pdf")
        self.drive.items["pineFolder01"]["name"] = "Attachments"
        self.assertEqual(self.read("pine", "quote.pdf")["sources"], ["m1", "m2"])

    def test_missing_failed_ambiguous_or_non_pdf_files_are_reported(self):
        for name in ("files.zip", "late.pdf", "nothing.pdf"):
            with self.assertRaisesRegex(CaseFileError, "No saved file"):
                self.read("pine", name)
        self.drive.ledger.append(["pine", LINK.format("photoFile001"), "m6", "s", "t6", "h9", "quote.pdf", "saved"])
        with self.assertRaisesRegex(CaseFileError, "More than one"):
            self.read("pine", "quote.pdf")
        photo = self.read("pine", "photo.jpg")
        self.assertIsNone(photo["pages"])
        self.assertIn("Only PDF", photo["issue"])
        self.drive.ledger[0] = list(LEDGER_COLUMNS[:6])
        with self.assertRaises(StorageInconsistentError):
            self.files.list("pine")

    def test_file_ids_come_only_from_drive_links(self):
        self.assertEqual(case_files.file_id(LINK.format("abcdefghij12")), "abcdefghij12")
        self.assertEqual(case_files.file_id("https://drive.google.com/open?id=abcdefghij12"), "abcdefghij12")
        with self.assertRaises(CaseFileError):
            case_files.file_id("https://example.test/elsewhere")


if __name__ == "__main__":
    unittest.main()
