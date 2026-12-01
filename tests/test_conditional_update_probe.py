"""Fictional in-memory conditional-update contract; not a Google Drive test."""
import unittest
from okf_memory.drive_adapter import MockDriveAdapter
from okf_memory.models import DrivePreconditionFailedError


class ConditionalUpdateProbe(unittest.TestCase):
    def test_stale_version_rejects_and_preserves_other_writer(self):
        store = MockDriveAdapter(dedicated_folder_id="fictional-folder")
        created = store.create_file("fictional.md", "initial", parent_id="fictional-folder")
        store.update_file(created.file_id, "other writer", expected_etag=created.etag)
        with self.assertRaises(DrivePreconditionFailedError):
            store.update_file(created.file_id, "stale writer", expected_etag=created.etag)
        self.assertEqual(store.get_file_content(created.file_id), "other writer")

    def test_matching_version_allows_update(self):
        store = MockDriveAdapter(dedicated_folder_id="fictional-folder")
        created = store.create_file("fictional.md", "initial", parent_id="fictional-folder")
        result = store.update_file(created.file_id, "updated", expected_etag=created.etag)
        self.assertNotEqual(created.etag, result.etag)
        self.assertEqual(store.get_file_content(created.file_id), "updated")
