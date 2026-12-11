import hashlib
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from veda_store import Store, StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name) / "data"
        self.old_data_dir = os.environ.get("VEDA_DATA_DIR")
        os.environ["VEDA_DATA_DIR"] = str(self.data_dir)

    def tearDown(self):
        if self.old_data_dir is None:
            os.environ.pop("VEDA_DATA_DIR", None)
        else:
            os.environ["VEDA_DATA_DIR"] = self.old_data_dir
        self.temp_dir.cleanup()

    def make_store(self):
        return Store()

    def test_project_and_context_are_empty_and_isolated(self):
        store = self.make_store()
        first = store.create_project("一期", "验证交付")
        second = store.create_project("二期")

        self.assertEqual(
            store.projects(),
            [
                {"id": first["id"], "name": "一期", "version": 1},
                {"id": second["id"], "name": "二期", "version": 1},
            ],
        )
        context = store.context(first["id"])
        self.assertEqual(
            context["project"],
            {"id": first["id"], "name": "一期", "goal": "验证交付", "version": 1},
        )
        self.assertEqual(context["records"], [])
        self.assertEqual(context["assets"], [])
        self.assertIsNone(context["checkpoint"])
        self.assertEqual(context["history"][0]["type"], "project_created")
        self.assertEqual(store.context(first["id"], include_history=False)["history"], [])

        with self.assertRaises(StoreError) as exc:
            store.context("missing")
        self.assertEqual(exc.exception.status, 404)

    def test_record_revision_preserves_history_and_is_idempotent(self):
        store = self.make_store()
        project = store.create_project("P")
        first = store.save_record(
            project["id"],
            project["version"],
            "record-1",
            {
                "title": "退款口径",
                "body": "先只读展示",
                "kind": "trial",
                "source_type": "user_reported",
                "confirmation": "reported",
            },
        )
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["version"], 2)
        self.assertEqual(
            store.save_record(
                project["id"],
                project["version"],
                "record-1",
                {
                    "title": "退款口径",
                    "body": "先只读展示",
                    "kind": "trial",
                    "source_type": "user_reported",
                    "confirmation": "reported",
                },
            ),
            first,
        )

        with self.assertRaisesRegex(StoreError, "请明确本次 confirmation"):
            store.save_record(
                project["id"], first["version"], "implicit-confirmation",
                {"id": first["id"], "body": "改为手工处理"},
            )
        revised = store.save_record(
            project["id"],
            first["version"],
            "record-2",
            {"id": first["id"], "body": "改为手工处理", "confirmation": "none"},
        )
        self.assertEqual(revised["id"], first["id"])
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["kind"], "trial")
        context = store.context(project["id"])
        self.assertEqual(len(context["records"]), 1)
        self.assertEqual(context["records"][0]["body"], "改为手工处理")
        revision_event = [
            event for event in context["history"] if event["type"] == "record_saved"
        ][-1]
        self.assertEqual(revision_event["before"]["body"], "先只读展示")
        self.assertEqual(revision_event["before"]["confirmation"], "reported")
        self.assertEqual(revision_event["after"]["body"], "改为手工处理")
        self.assertEqual(revision_event["after"]["confirmation"], "none")

    def test_retried_project_creation_returns_the_original_receipt(self):
        store = self.make_store()
        first = store.create_project("一期", "核对设计稿", request_id="new-project")
        store.save_record(first["id"], first["version"], "decision", {"title": "范围"})
        self.assertEqual(store.create_project("一期", "核对设计稿", request_id="new-project"), first)
        with self.assertRaises(StoreError) as conflict:
            store.create_project("另外一期", request_id="new-project")
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(len(store.projects()), 1)

    def test_asset_bytes_are_deduplicated_and_basis_changes_need_review(self):
        store = self.make_store()
        project = store.create_project("P")
        record = store.save_record(
            project["id"], project["version"], "record", {"title": "依据", "body": "v1"}
        )
        content = b"immutable snapshot"
        first = store.save_asset(
            project["id"], record["version"], "asset-1", "build.zip", content, [record["id"]]
        )
        second = store.save_asset(
            project["id"], first["version"], "asset-2", "same-bytes.zip", content, [record["id"]]
        )
        self.assertEqual(first["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["created_version"], 3)
        self.assertTrue(first["created_at"])
        self.assertEqual(store.asset(project["id"], first["id"])[1], content)
        with closing(sqlite3.connect(store.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 1)

        revised = store.save_record(
            project["id"], second["version"], "record-2", {"id": record["id"], "body": "v2"}
        )
        self.assertEqual(revised["version"], second["version"] + 1)
        assets = store.context(project["id"])["assets"]
        self.assertTrue(all(asset["needs_review"] for asset in assets))

    def test_original_confirmation_requires_project_snapshot_and_source(self):
        store = self.make_store()
        project = store.create_project("P")
        with self.assertRaises(StoreError):
            store.save_record(
                project["id"],
                project["version"],
                "bad",
                {
                    "title": "确认",
                    "body": "没有原件",
                    "source_type": "original",
                    "confirmation": "original",
                    "source": "第 2 页",
                    "quote": "原文",
                },
            )

        self.assertEqual(store.context(project["id"])["records"], [])

        asset = store.save_asset(
            project["id"], project["version"], "asset", "mail.eml", b"mail body", []
        )
        record = store.save_record(
            project["id"],
            asset["version"],
            "good",
            {
                "title": "确认",
                "body": "原件支持",
                "source_type": "original",
                "confirmation": "original",
                "source": "mail.eml",
                "quote": "原文",
                "source_asset_id": asset["id"],
            },
        )
        self.assertEqual(record["confirmation"], "original")

        with self.assertRaises(StoreError):
            store.save_record(
                project["id"],
                record["version"],
                "fake",
                {
                    "title": "冒充",
                    "body": "转述",
                    "source_type": "user_reported",
                    "confirmation": "original",
                    "source": "转述",
                    "quote": "据说",
                },
            )

    def test_invalid_record_types_are_store_errors(self):
        store = self.make_store()
        project = store.create_project("P")
        with self.assertRaises(StoreError):
            store.save_record(
                project["id"], project["version"], "bad-type", {"title": object(), "body": "x"}
            )
        with self.assertRaises(StoreError):
            store.save_record(
                project["id"], project["version"], "bad-field", {1: "title", "body": "x"}
            )
        self.assertEqual(store.context(project["id"])["records"], [])

    def test_stale_write_is_a_conflict_proposal_and_does_not_change_current(self):
        store = self.make_store()
        project = store.create_project("P")
        first = store.save_record(
            project["id"], project["version"], "r1", {"title": "现行", "body": "A"}
        )
        store.save_checkpoint(project["id"], first["version"], "c1", "已停在 A", "继续 B")

        with self.assertRaises(StoreError) as exc:
            store.save_record(
                project["id"], first["version"], "stale", {"title": "旧提议", "body": "不覆盖"}
            )
        self.assertEqual(exc.exception.status, 409)
        context = store.context(project["id"])
        self.assertEqual(context["project"]["version"], 3)
        self.assertEqual(context["records"][0]["title"], "现行")
        conflicts = [
            event for event in context["history"] if "conflict_proposal" in event["type"]
        ]
        self.assertTrue(conflicts)
        self.assertEqual(conflicts[-1]["after"]["title"], "旧提议")
        with self.assertRaises(StoreError) as same_request:
            store.save_record(
                project["id"], first["version"], "stale", {"title": "旧提议", "body": "不覆盖"}
            )
        self.assertEqual(same_request.exception.status, 409)
        self.assertEqual(
            len(
                [
                    event
                    for event in store.context(project["id"])["history"]
                    if "conflict_proposal" in event["type"]
                ]
            ),
            1,
        )
        with self.assertRaises(StoreError) as different_payload:
            store.save_record(
                project["id"], first["version"], "stale", {"title": "另一提议", "body": "拒绝"}
            )
        self.assertEqual(different_payload.exception.status, 409)

    def test_checkpoint_and_project_boundaries(self):
        store = self.make_store()
        first = store.create_project("一")
        second = store.create_project("二")
        record = store.save_record(
            first["id"], first["version"], "r", {"title": "A", "body": "B"}
        )
        asset = store.save_asset(
            first["id"], record["version"], "a", "a.txt", b"a", [record["id"]]
        )
        checkpoint = store.save_checkpoint(
            first["id"],
            asset["version"],
            "cp",
            "已保存",
            "检查",
            "有",
            "无",
            [asset["id"]],
            [record["id"]],
        )
        self.assertEqual(checkpoint["record_ids"], [record["id"]])
        context = store.context(first["id"])
        self.assertEqual(context["checkpoint"]["done"], "已保存")
        self.assertEqual(context["checkpoint"]["asset_ids"], [asset["id"]])
        self.assertEqual(context["checkpoint"]["record_ids"], [record["id"]])

        with self.assertRaises(StoreError) as wrong_asset:
            store.asset(second["id"], asset["id"])
        self.assertEqual(wrong_asset.exception.status, 404)
        with self.assertRaises(StoreError) as wrong_record_ref:
            store.save_asset(second["id"], second["version"], "cross", "x", b"x", [record["id"]])
        self.assertEqual(wrong_record_ref.exception.status, 404)

    def test_env_override_and_foreign_keys(self):
        store = self.make_store()
        self.assertEqual(store.db_path, self.data_dir / "veda.sqlite3")
        conn = store._connect()
        try:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
