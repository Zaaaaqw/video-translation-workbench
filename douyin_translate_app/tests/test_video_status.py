import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from douyin_translate_app.app import app, INDEX_HTML
from douyin_translate_app.content_store import DouyinItem, discover_douyin_items, save_workflow_status, delete_douyin_item


class VideoStatusTests(unittest.TestCase):
    def test_status_roundtrip_reset_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video_id = "9000000000000000007"
            video = root / f"douyin_video_{video_id}.mp4"
            video.write_bytes(b"source unchanged")
            item = discover_douyin_items(root)[0]
            save_workflow_status(item, "published", root=root)
            reloaded = discover_douyin_items(root)[0]
            self.assertEqual(reloaded.workflow_status, "published")
            self.assertTrue(reloaded.public_dict()["workflow_status_manual"])
            self.assertFalse(reloaded.dubbed)
            self.assertEqual(video.read_bytes(), b"source unchanged")
            save_workflow_status(reloaded, "auto", root=root)
            self.assertEqual(discover_douyin_items(root)[0].workflow_status, "auto")
            delete_douyin_item(video_id, root=root)
            self.assertFalse((root / "translations" / video_id).exists())

    def test_invalid_status_and_path_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                save_workflow_status(DouyinItem("9000000000000000007"), "invalid", root=root)
            with self.assertRaises(ValueError):
                save_workflow_status(DouyinItem("../outside"), "published", root=root)
            self.assertEqual(list(root.iterdir()), [])

    def test_api_auth_validation_and_not_found(self):
        with patch("douyin_translate_app.app._admin_credentials", return_value=("admin", "test-password")):
            client = TestClient(app)
            endpoint = "/api/items/9000000000000000007/status"
            self.assertEqual(client.put(endpoint, json={"status":"published"}).status_code, 401)
            self.assertEqual(client.put(endpoint, json={"status":"invalid"}, auth=("admin","test-password")).status_code, 422)
            with patch("douyin_translate_app.app._library_item", return_value=None):
                self.assertEqual(client.put(endpoint, json={"status":"published"}, auth=("admin","test-password")).status_code, 404)

    def test_api_updates_local_label_without_platform_call(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = DouyinItem("9000000000000000007")
            with patch("douyin_translate_app.app._admin_credentials", return_value=("admin","test-password")), patch("douyin_translate_app.app._library_item", return_value=item), patch("douyin_translate_app.content_store.default_library_root", return_value=root), patch("douyin_translate_app.app.initialize_direct_post") as publish:
                response = TestClient(app).put(f"/api/items/{item.video_id}/status", json={"status":"published"}, auth=("admin","test-password"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["item"]["workflow_status"], "published")
                publish.assert_not_called()

    def test_card_contains_both_actions(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('class="secondary mark-published"', html)
        self.assertIn("取消已发布标记", html)
        self.assertIn('class="danger delete"', html)
        self.assertIn("/status`, {method:'PUT'", html)


    def test_v2_status_and_delete_persist(self):
        from douyin_translate_app.job_store import WorkflowJobStore
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = WorkflowJobStore(root / "jobs.sqlite3")
            job = store.create("test video", "original")
            video_id = "9000000000000000007"
            (root / f"douyin_video_{video_id}.mp4").write_bytes(b"source")
            item = discover_douyin_items(root)[0]
            store.update(job["job_id"], status="ready", video_id=video_id)
            with patch("douyin_translate_app.app.WORKFLOW_STORE", store), patch("douyin_translate_app.app._admin_credentials", return_value=("admin","test-password")), patch("douyin_translate_app.app._library_item", side_effect=lambda value: next(iter(discover_douyin_items(root)), None)), patch("douyin_translate_app.app.default_library_root", return_value=root), patch("douyin_translate_app.content_store.default_library_root", return_value=root), patch("douyin_translate_app.app.load_publish_job", return_value=None):
                client = TestClient(app)
                auth = ("admin","test-password")
                endpoint = f"/api/workflows/{job['job_id']}"
                result = client.put(endpoint + "/status", json={"status":"published"}, auth=auth)
                self.assertEqual(result.status_code, 200)
                self.assertTrue(result.json()["job"]["published_manually"])
                self.assertTrue(client.get("/api/workflows", auth=auth).json()["jobs"][0]["published_manually"])
                self.assertEqual(store.get(job["job_id"])["status"], "ready")
                self.assertEqual(client.put(endpoint + "/status", json={"status":"auto"}, auth=auth).status_code, 200)
                self.assertFalse(client.get(endpoint, auth=auth).json()["job"]["published_manually"])
                result = client.delete(endpoint + "/video", auth=auth)
                self.assertEqual(result.status_code, 200)
                self.assertIsNone(store.get(job["job_id"]))
                self.assertFalse((root / f"douyin_video_{video_id}.mp4").exists())

    def test_v2_blocks_active_deletion_and_marking(self):
        from douyin_translate_app.job_store import WorkflowJobStore
        with tempfile.TemporaryDirectory() as directory:
            store = WorkflowJobStore(Path(directory) / "jobs.sqlite3")
            job = store.create("test video", "original")
            with patch("douyin_translate_app.app.WORKFLOW_STORE", store), patch("douyin_translate_app.app._admin_credentials", return_value=("admin","test-password")), patch("douyin_translate_app.app.delete_item") as remove:
                client = TestClient(app)
                endpoint = f"/api/workflows/{job['job_id']}"
                auth = ("admin","test-password")
                self.assertEqual(client.delete(endpoint + "/video", auth=auth).status_code, 409)
                self.assertEqual(client.put(endpoint + "/status", json={"status":"published"}, auth=auth).status_code, 409)
                remove.assert_not_called()

    def test_v2_contains_actions(self):
        script = (INDEX_HTML.parents[1] / "static" / "studio.js").read_text(encoding="utf-8")
        self.assertIn('makeButton("删除视频"', script)
        self.assertIn('"标记已发布"', script)
        self.assertIn('addVideoActions(job, videoActions)', script)
