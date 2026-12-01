"""Google Docs case cards and Index rows (M2a), against a simulated Drive, Docs and Sheets."""

import itertools
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from okf_memory.case_card import refresh_case
from okf_memory.drive_memory import (
    ALLOWED_METHODS, BLOCK_BEGIN, BLOCK_END, CardEditedOutside, CardWriteConflict, DocsCardStore,
    GWSWorkspace, INDEX_COLUMNS, WorkspaceError, render_document,
)
from okf_memory.mail_reader import BriefConfig, timestamp
from okf_memory.models import StorageInconsistentError


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "gmail_brief"
FIRST = timestamp("2026-11-04T08:09:00Z")
SECOND = timestamp("2026-11-04T08:10:00Z")
FOLDER = "secretaryFolder0001"
SHEET = "secretarySheet00001"
DOC = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


class FakeWorkspace:
    """In-memory Drive files, Docs bodies with revision IDs, and the Index tab."""

    def __init__(self, index_cases=("atlas", "lantern")):
        self.files = {FOLDER: {"id": FOLDER, "name": "Claude Secretary", "mimeType": FOLDER_MIME, "parents": ["root"]}}
        self.docs = {}
        self.index = [list(INDEX_COLUMNS)] + [[case, f"Case/{case}", f"Mail about {case}", "", "", ""]
                                              for case in index_cases]
        self.calls = []
        self.ids = (f"generated{n:011d}" for n in itertools.count(1))
        # The worker makes one folder per Index case before any card is written.
        for case in index_cases:
            self.files[f"worker{case:>12}".replace(" ", "0")[:20]] = {
                "id": f"worker{case:>12}".replace(" ", "0")[:20], "name": case, "mimeType": FOLDER_MIME, "parents": [FOLDER]}
        self.before_update = None
        self.transform = lambda text: text

    def call(self, method, params, body=None):
        method = tuple(method)
        assert method in ALLOWED_METHODS, method
        self.calls.append(method)
        if method == ("drive", "files", "list"):
            parent, name, mime = re.fullmatch(
                r"'([^']+)' in parents and name = '((?:[^'\\]|\\.)*)' and mimeType = '([^']+)' and trashed = false",
                params["q"]).groups()
            return {"files": [dict(f) for f in self.files.values()
                              if parent in f["parents"] and f["name"] == name and f["mimeType"] == mime]}
        if method == ("drive", "files", "create"):
            file_id = next(self.ids)
            self.files[file_id] = {"id": file_id, "name": body["name"], "mimeType": body["mimeType"],
                                   "parents": list(body["parents"]),
                                   "webViewLink": f"https://docs.example.test/{file_id}"}
            if body["mimeType"] == DOC:
                self.docs[file_id] = {"text": "", "rev": 1}
            return {"id": file_id, "webViewLink": self.files[file_id]["webViewLink"]}
        if method == ("docs", "documents", "get"):
            doc = self.docs[params["documentId"]]
            text = doc["text"] + "\n"
            return {"revisionId": f"rev{doc['rev']}", "body": {"content": [
                {"endIndex": 1},
                {"paragraph": {"elements": [{"textRun": {"content": text}}]}, "endIndex": 1 + utf16(text)}]}}
        if method == ("docs", "documents", "batchUpdate"):
            if self.before_update:
                self.before_update()
            doc = self.docs[params["documentId"]]
            required = body.get("writeControl", {}).get("requiredRevisionId")
            if required is not None and required != f"rev{doc['rev']}":
                raise WorkspaceError(400, "The required revision ID does not match the latest revision.")
            text = doc["text"]
            for request in body["requests"]:
                if "deleteContentRange" in request:
                    span = request["deleteContentRange"]["range"]
                    assert (span["startIndex"], span["endIndex"]) == (1, 1 + utf16(text))
                    text = ""
                else:
                    assert request["insertText"]["location"]["index"] == 1
                    text = request["insertText"]["text"] + text
            doc["text"], doc["rev"] = self.transform(text), doc["rev"] + 1
            return {}
        if method == ("sheets", "spreadsheets", "values", "get"):
            assert (params["spreadsheetId"], params["range"]) == (SHEET, "Index!A1:F")
            return {"values": [list(row) for row in self.index]}
        if method == ("sheets", "spreadsheets", "values", "update"):
            row = int(re.fullmatch(r"Index!D(\d+):F\1", params["range"]).group(1))
            assert params["valueInputOption"] == "RAW"
            self.index[row - 1][3:6] = body["values"][0]
            return {}
        raise AssertionError(method)

    def edit(self, doc_id, text):
        self.docs[doc_id] = {"text": text, "rev": self.docs[doc_id]["rev"] + 1}

    def card_id(self, case):
        folder = next(f for f in self.files.values() if f["name"] == case and FOLDER in f["parents"])
        return next(f["id"] for f in self.files.values() if f["parents"] == [folder["id"]] and f["name"] == "Card")


class Scenario:
    """The restart-with-correction scenario from test_case_card, for either backend."""

    def __init__(self, root):
        fixture = root / "fixture"
        shutil.copytree(FIXTURE, fixture)
        opening = fixture / "M01.txt"
        opening.write_text(opening.read_text() + "Also send the independent stencil proof.\n")
        self.config = BriefConfig.load(fixture / "demo.json")
        self.approval = {"case": "atlas", "opening_id": "M01", "slot": 1, "state": "our_reply",
                         "action": "Approve the Atlas estimate", "due_at": "2026-11-06", "sources": ["M01"]}
        self.proof = {**self.approval, "slot": 2, "action": "Send the stencil proof", "due_at": None}

    def first(self, *args, **kwargs):
        return {"actions": [self.approval, self.proof], "corrections": [], "attachment_facts": []}

    def update(self, config, records, pdf, *, prior_actions):
        return {"actions": [{**self.approval, "due_at": "2026-11-09", "sources": ["M01", "M04"]}],
                "corrections": [{"case": "atlas", "previous_id": "M01", "correction_id": "M04",
                                 "previous_value": "November 6", "current_value": "November 9"}],
                "attachment_facts": []}


class DriveMemoryTests(unittest.TestCase):
    def store(self, workspace, scenario):
        return DocsCardStore(workspace, FOLDER, SHEET, scenario.config.account)

    def test_docs_and_markdown_backends_agree_and_a_fresh_process_resumes(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            local = Path(temp) / "local"
            expected = [refresh_case(s.config, "atlas", FIRST, local, classifier=s.first),
                        refresh_case(s.config, "atlas", SECOND, local, classifier=s.update),
                        refresh_case(s.config, "atlas", SECOND, local)]
            ws = FakeWorkspace()
            # Each refresh uses a new store object, as a fresh process would.
            got = [refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s)),
                   refresh_case(s.config, "atlas", SECOND, None, classifier=s.update, storage=self.store(ws, s)),
                   refresh_case(s.config, "atlas", SECOND, None, storage=self.store(ws, s))]
            self.assertEqual(got, expected)
            self.assertEqual([r["revision"] for r in got], [1, 2, 2])
            self.assertEqual(got[2]["new_bodies_read"], 0)
            self.assertEqual(ws.calls.count(("docs", "documents", "batchUpdate")), 2)

            rows = dict(self.store(ws, s).read_index())
            doc_id = ws.card_id("atlas")
            self.assertEqual(rows[2]["card_link"], f"https://docs.example.test/{doc_id}")
            self.assertEqual((rows[2]["card_updated_at"], rows[2]["mail_checked_through"]),
                             (SECOND.isoformat(), SECOND.isoformat()))
            self.assertEqual(rows[2]["routing_description"], "Mail about atlas")
            self.assertEqual(ws.index[2], ["lantern", "Case/lantern", "Mail about lantern", "", "", ""])

    def test_card_doc_reads_as_a_plain_document(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
            result = refresh_case(s.config, "atlas", SECOND, None, classifier=s.update, storage=self.store(ws, s))
            text = ws.docs[ws.card_id("atlas")]["text"]
            summary = text[:text.index(BLOCK_BEGIN)]
            self.assertTrue(summary.startswith("Accounting / Atlas — case card\n"))
            self.assertIn(f"Mail checked through: {SECOND.isoformat()}", summary)
            self.assertIn("- Reply owed by us, due 2026-11-09: Approve the Atlas estimate", summary)
            for action in result["actions"]:
                self.assertIn(f"Request ID {action['id']}.", summary)
            self.assertIn("- November 6 → November 9 (message M01 corrected by M04)", summary)
            self.assertIn("M04.txt", summary)
            self.assertIn("- Revision 1, mail checked through", summary)
            self.assertTrue(text.endswith(BLOCK_END))

    def test_hand_edit_is_refused_until_the_written_version_is_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
            doc_id = ws.card_id("atlas")
            written = ws.docs[doc_id]["text"]
            edits = [written.replace("Approve the Atlas", "Reject the Atlas", 1),
                     written.replace('"revision": 1', '"revision": 7', 1),
                     written.replace(BLOCK_END, "", 1),
                     written + "\nOwner note"]
            for edited in edits:
                ws.edit(doc_id, edited)
                updates = ws.calls.count(("docs", "documents", "batchUpdate"))
                with self.assertRaises(CardEditedOutside) as caught:
                    refresh_case(s.config, "atlas", SECOND, None, classifier=s.update, storage=self.store(ws, s))
                self.assertIn(f"Restore the version written at {FIRST.isoformat()}", str(caught.exception))
                self.assertEqual(ws.docs[doc_id]["text"], edited)
                self.assertEqual(ws.calls.count(("docs", "documents", "batchUpdate")), updates)
            ws.edit(doc_id, written)  # what "Restore this version" in version history does
            result = refresh_case(s.config, "atlas", SECOND, None, classifier=s.update, storage=self.store(ws, s))
            self.assertEqual(result["revision"], 2)

    def test_write_based_on_an_older_revision_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
            doc_id = ws.card_id("atlas")
            written = ws.docs[doc_id]["text"]
            store = self.store(ws, s)
            card = store.read_card("atlas")
            ws.edit(doc_id, written)  # another writer saved a new revision meanwhile
            with self.assertRaises(CardWriteConflict):
                store.write_card(card)
            self.assertEqual(ws.docs[doc_id]["rev"], 3)

            store = self.store(ws, s)
            card = store.read_card("atlas")
            ws.before_update = lambda: ws.edit(doc_id, written)  # a change that lands just before the write
            with self.assertRaises(CardWriteConflict):
                store.write_card(card)
            self.assertEqual(ws.docs[doc_id]["text"], written)

            fresh = self.store(ws, s)
            with self.assertRaises(CardWriteConflict):
                fresh.write_card(card)  # never replaces a card it has not read

    def test_a_card_that_reads_back_differently_is_not_indexed(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            ws.transform = lambda text: text.replace(" — ", " - ")
            with self.assertRaises(StorageInconsistentError):
                refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
            self.assertNotIn(("sheets", "spreadsheets", "values", "update"), ws.calls)
            self.assertEqual(ws.index[1][3:], ["", "", ""])

    def test_index_row_is_required_before_any_write(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            for cases in ((), ("atlas", "atlas")):
                ws = FakeWorkspace(index_cases=cases)
                with self.assertRaises(StorageInconsistentError):
                    refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
                self.assertNotIn(("drive", "files", "create"), ws.calls)
                self.assertNotIn(("docs", "documents", "batchUpdate"), ws.calls)
            ws = FakeWorkspace()
            ws.index[0][2] = "routing"
            with self.assertRaises(StorageInconsistentError):
                refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))

    def test_lookup_stays_in_the_secretary_folder_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            ws.files["elsewhereFolder01"] = {"id": "elsewhereFolder01", "name": "atlas", "mimeType": FOLDER_MIME,
                                             "parents": ["root"]}
            ws.files["elsewhereCard0001"] = {"id": "elsewhereCard0001", "name": "Card", "mimeType": DOC,
                                             "parents": ["elsewhereFolder01"]}
            ws.docs["elsewhereCard0001"] = {"text": "not ours", "rev": 1}
            store = self.store(ws, s)
            self.assertFalse(store.card_exists("atlas"))
            refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=store)
            self.assertEqual(ws.docs["elsewhereCard0001"]["text"], "not ours")
            folder = next(f["id"] for f in ws.files.values() if f["name"] == "atlas" and FOLDER in f["parents"])
            ws.files["duplicateCard001"] = {"id": "duplicateCard001", "name": "Card", "mimeType": DOC, "parents": [folder]}
            with self.assertRaises(StorageInconsistentError):
                self.store(ws, s).card_exists("atlas")
            with self.assertRaises(ValueError):
                self.store(ws, s).card_exists("atlas' or name != '")

    def test_workspace_client_allows_no_destructive_or_sharing_method(self):
        allowed_verbs = {"list", "get", "create", "batchUpdate", "update", "append"}
        for method in ALLOWED_METHODS:
            self.assertIn(method[-1], allowed_verbs)
            self.assertNotIn("permissions", method)
            if method[-1] in ("update", "append"):
                self.assertEqual(method[:3], ("sheets", "spreadsheets", "values"))
        self.assertNotIn("gmail", {m[0] for m in ALLOWED_METHODS})
        client = GWSWorkspace(runner=lambda *a, **k: self.fail("must not run"))
        for method in (("drive", "files", "delete"), ("drive", "files", "update"), ("drive", "permissions", "create"),
                       ("drive", "files", "emptyTrash"), ("gmail", "users", "messages", "send"),
                       ("gmail", "users", "drafts", "create")):
            with self.assertRaises(PermissionError):
                client.call(method, {})

    def test_gws_command_environment_and_error_mapping(self):
        seen = {}

        def runner(cmd, **kwargs):
            seen.update(cmd=cmd, env=kwargs["env"], timeout=kwargs["timeout"])
            out = seen.get("reply", "Using keyring backend: keyring\n{\"revisionId\": \"r1\"}")
            return SimpleNamespace(stdout=out, returncode=seen.get("code", 0))

        client = GWSWorkspace("/private/profile", runner=runner)
        self.assertEqual(client.call(("docs", "documents", "get"), {"documentId": "doc1"}), {"revisionId": "r1"})
        self.assertEqual(seen["cmd"], ["gws", "docs", "documents", "get", "--params", '{"documentId":"doc1"}'])
        self.assertEqual(seen["env"]["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"], "/private/profile")
        client.call(("docs", "documents", "batchUpdate"), {"documentId": "doc1"}, {"requests": []})
        self.assertEqual(seen["cmd"][-2:], ["--json", '{"requests":[]}'])
        seen.update(reply='{"error": {"code": 403, "message": "insufficient scopes"}}\nerror[api]: insufficient scopes', code=1)
        with self.assertRaises(WorkspaceError) as caught:
            client.call(("docs", "documents", "get"), {"documentId": "doc1"})
        self.assertEqual(caught.exception.code, 403)
        seen.update(reply="not json", code=0)
        with self.assertRaises(WorkspaceError):
            client.call(("docs", "documents", "get"), {"documentId": "doc1"})

    def test_cli_rejects_an_incomplete_docs_configuration(self):
        from okf_memory.case_card import _docs_store
        from okf_memory.mail_reader import BriefConfigError
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "docs.json"
            path.write_text(json.dumps({"folder_id": FOLDER, "sheet_id": SHEET}))
            with self.assertRaises(BriefConfigError):
                _docs_store(path, "desk@example.test")
            path.write_text(json.dumps({"folder_id": FOLDER, "sheet_id": SHEET, "gws_config_dir": temp}))
            store = _docs_store(path, "desk@example.test")
            self.assertEqual((store.folder_id, store.workspace.config_dir), (FOLDER, temp))

    def test_render_is_stable_and_needs_a_case_card_body(self):
        with tempfile.TemporaryDirectory() as temp:
            s = Scenario(Path(temp))
            ws = FakeWorkspace()
            refresh_case(s.config, "atlas", FIRST, None, classifier=s.first, storage=self.store(ws, s))
            card = self.store(ws, s).read_card("atlas")
            self.assertEqual(render_document(card, s.config.account), ws.docs[ws.card_id("atlas")]["text"])
            card.body_markdown = "plain text"
            with self.assertRaises(ValueError):
                render_document(card, s.config.account)


if __name__ == "__main__":
    unittest.main()
