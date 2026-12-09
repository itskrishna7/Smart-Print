import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

os.environ["SMARTPRINT_ENV"] = "development"

import main


class RetentionCursor:
    def __init__(
        self,
        batch_files,
        *,
        completed_documents=None,
        unfinished_documents=None,
        unfinished_legacy_files=None,
        expired_exports=None,
    ):
        self.batch_files = batch_files
        self.completed_documents = (
            [{"document_id": 7, "storage_filename": "expired-source.pdf"}]
            if completed_documents is None
            else completed_documents
        )
        self.unfinished_documents = unfinished_documents or []
        self.unfinished_legacy_files = unfinished_legacy_files or []
        self.expired_exports = (
            [{"export_id": "completed-export"}]
            if expired_exports is None
            else [{"export_id": export_id} for export_id in expired_exports]
        )
        self.rows = []
        self.current_export_id = None
        self.deleted_documents = []
        self.deleted_exports = []
        self.queries = []
        self.cutoff = None
        self.unfinished_cutoff = None

    def execute(self, query, params=()):
        self.queries.append((query, params))
        if "SELECT d.document_id, d.storage_filename" in query:
            if "o.order_status = 'Completed'" in query:
                self.cutoff = params[0]
                self.rows = self.completed_documents
            else:
                self.unfinished_cutoff = params[0]
                self.rows = self.unfinished_documents
        elif "SELECT o.filename" in query:
            self.rows = (
                []
                if "o.order_status = 'Completed'" in query
                else self.unfinished_legacy_files
            )
        elif "SELECT be.export_id" in query:
            self.rows = self.expired_exports
        elif "SELECT filename FROM batch_export_files" in query:
            self.current_export_id = params[0]
            self.rows = [{"filename": name} for name in self.batch_files[self.current_export_id]]
        elif "DELETE FROM batch_exports" in query:
            self.deleted_exports.append(params[0])

    def executemany(self, query, params):
        self.queries.append((query, params))
        self.deleted_documents.extend(row[0] for row in params)

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class RetentionConnection:
    def __init__(self, cursor):
        self.test_cursor = cursor
        self.committed = False

    def cursor(self, **kwargs):
        return self.test_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


class FileRetentionTests(unittest.TestCase):
    def test_completed_files_expire_but_uncompleted_batch_files_are_not_selected(self):
        with tempfile.TemporaryDirectory() as upload_dir:
            expired_source = os.path.join(upload_dir, "expired-source.pdf")
            expired_batch = os.path.join(upload_dir, "expired-batch.pdf")
            pending_batch = os.path.join(upload_dir, "pending-batch.pdf")
            for path in (expired_source, expired_batch, pending_batch):
                with open(path, "wb") as file:
                    file.write(b"test PDF data")

            cursor = RetentionCursor({
                "completed-export": ["expired-batch.pdf"],
                "pending-export": ["pending-batch.pdf"],
            })
            connection = RetentionConnection(cursor)
            with patch.object(main, "UPLOAD_DIR", upload_dir), patch.object(
                main, "get_db_connection", return_value=connection
            ):
                result = main.cleanup_expired_files()

            self.assertFalse(os.path.exists(expired_source))
            self.assertFalse(os.path.exists(expired_batch))
            self.assertTrue(os.path.exists(pending_batch))
            self.assertEqual(result, {"documents": 1, "batch_exports": 1})
            self.assertEqual(cursor.deleted_documents, [7])
            self.assertEqual(cursor.deleted_exports, ["completed-export"])
            self.assertTrue(connection.committed)
            self.assertTrue(any("o.order_status = 'Completed'" in query for query, _ in cursor.queries))
            self.assertTrue(any("COUNT(DISTINCT beo.order_id)" in query for query, _ in cursor.queries))
            age_seconds = (datetime.now(timezone.utc) - cursor.cutoff).total_seconds()
            self.assertAlmostEqual(age_seconds, main.FILE_RETENTION_DAYS * 24 * 60 * 60, delta=5)

    def test_unfinished_order_files_expire_after_configured_retention(self):
        with tempfile.TemporaryDirectory() as upload_dir:
            expired_document = os.path.join(upload_dir, "expired-unfinished.pdf")
            expired_legacy_file = os.path.join(upload_dir, "expired-legacy.pdf")
            expired_batch_file = os.path.join(upload_dir, "expired-batch.pdf")
            for path in (expired_document, expired_legacy_file, expired_batch_file):
                with open(path, "wb") as file:
                    file.write(b"test PDF data")

            cursor = RetentionCursor(
                {"expired-unfinished-export": ["expired-batch.pdf"]},
                completed_documents=[],
                unfinished_documents=[
                    {"document_id": 8, "storage_filename": "expired-unfinished.pdf"}
                ],
                unfinished_legacy_files=[{"filename": "expired-legacy.pdf"}],
                expired_exports=["expired-unfinished-export"],
            )
            connection = RetentionConnection(cursor)
            with patch.object(main, "UPLOAD_DIR", upload_dir), patch.object(
                main, "get_db_connection", return_value=connection
            ), patch.object(main, "UNFINISHED_FILE_RETENTION_DAYS", 1):
                result = main.cleanup_expired_files()

            self.assertFalse(os.path.exists(expired_document))
            self.assertFalse(os.path.exists(expired_legacy_file))
            self.assertFalse(os.path.exists(expired_batch_file))
            self.assertEqual(result, {"documents": 1, "batch_exports": 1})
            self.assertEqual(cursor.deleted_documents, [8])
            self.assertEqual(cursor.deleted_exports, ["expired-unfinished-export"])
            age_seconds = (
                datetime.now(timezone.utc) - cursor.unfinished_cutoff
            ).total_seconds()
            self.assertAlmostEqual(age_seconds, 24 * 60 * 60, delta=5)
            self.assertTrue(
                any(
                    "o.order_status <> 'Completed'" in query
                    and "o.created_at <= %s" in query
                    for query, _ in cursor.queries
                )
            )

    def test_file_deletion_rejects_paths_outside_upload_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            upload_dir = os.path.join(temp_dir, "uploads")
            os.makedirs(upload_dir)
            outside_file = os.path.join(temp_dir, "keep.pdf")
            with open(outside_file, "wb") as file:
                file.write(b"keep")

            with patch.object(main, "UPLOAD_DIR", upload_dir):
                self.assertFalse(main._delete_upload_file("..\\keep.pdf"))

            self.assertTrue(os.path.exists(outside_file))

    def test_object_storage_delete_handles_missing_and_transient_errors(self):
        class MissingStorage:
            def delete(self, key):
                raise main.ObjectNotFoundError("already deleted")

        class UnavailableStorage:
            def delete(self, key):
                raise main.ObjectStorageError("storage unavailable")

        with patch.object(main, "OBJECT_STORAGE", MissingStorage()):
            self.assertTrue(main._delete_upload_file("expired.pdf"))

        with (
            patch.object(main, "OBJECT_STORAGE", UnavailableStorage()),
            self.assertLogs("main", level="ERROR"),
        ):
            self.assertFalse(main._delete_upload_file("expired.pdf"))

    def test_get_db_connection_retries_transient_operational_error(self):
        sentinel = object()
        with (
            patch.object(main, "DATABASE_URL", "postgresql://user:pass@db.neon.tech/neondb"),
            patch.object(
                main.psycopg,
                "connect",
                side_effect=[main.psycopg.OperationalError("wake up"), sentinel],
            ) as connect,
            patch.object(main.time, "sleep"),
            self.assertLogs("main", level="WARNING"),
        ):
            result = main.get_db_connection()

        self.assertIs(result, sentinel)
        self.assertEqual(connect.call_count, 2)

    def test_health_endpoint_returns_ok(self):
        self.assertEqual(main.health_check(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
