import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import douyin_translate_app.app as app_module
from douyin_translate_app.job_store import WorkflowJobStore


class WorkflowLifecycleUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = WorkflowJobStore(self.root / "jobs.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_smart_dub_removes_source_speech(self):
        with patch.object(app_module, "_dub_one", return_value={"manifest": {"output_video": "en.mp4"}}) as dub:
            app_module._workflow_dub("123456789012")
        request = dub.call_args.args[1]
        self.assertFalse(request.preserve_original_audio)
        self.assertEqual(request.original_audio_volume, 0)

    def test_api_completion_moves_ready_job_to_completed(self):
        video_id = "123456789012"
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="ready", video_id=video_id)
        with patch.object(app_module, "WORKFLOW_STORE", self.store), patch.object(app_module, "_schedule_completed_retention"):
            app_module._complete_workflow_publish(video_id, {"status": "PUBLISH_COMPLETE", "workflow_job_id": job["job_id"]})
        self.assertEqual(self.store.get(job["job_id"])["status"], "completed")

    def test_workflow_list_reconciles_saved_tiktok_success(self):
        video_id = "123456789012"
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="ready", video_id=video_id)
        ledger = {video_id: {"status": "PUBLISH_COMPLETE", "workflow_job_id": job["job_id"]}}
        with patch.object(app_module, "WORKFLOW_STORE", self.store), patch.object(app_module, "load_publish_jobs", return_value=ledger), patch.object(app_module, "_schedule_completed_retention"), patch.object(app_module, "default_library_root", return_value=self.root), patch.object(app_module, "_admin_credentials", return_value=("admin", "test-password")):
            response = TestClient(app_module.app).get("/api/workflows", auth=("admin", "test-password"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["jobs"][0]["status"], "completed")
        self.assertTrue(response.json()["jobs"][0]["published_via_api"])

    def test_stale_queued_publish_without_remote_id_becomes_retryable(self):
        video_id = "123456789012"
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="ready", video_id=video_id)
        ledger = {video_id: {"status": "QUEUED", "workflow_job_id": job["job_id"], "publish_id": "", "updated_at": "2020-01-01T00:00:00+00:00"}}
        failed = {**ledger[video_id], "status": "FAILED"}
        with patch.object(app_module, "WORKFLOW_STORE", self.store), patch.object(app_module, "save_publish_job", return_value=failed) as save:
            app_module._reconcile_publish_statuses([self.store.get(job["job_id"])], ledger)
        save.assert_called_once()
        self.assertEqual(ledger[video_id]["status"], "FAILED")

    def test_pending_and_failed_publish_do_not_complete(self):
        video_id = "123456789012"
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="ready", video_id=video_id)
        with patch.object(app_module, "WORKFLOW_STORE", self.store):
            app_module._complete_workflow_publish(video_id, {"status": "PROCESSING_UPLOAD"})
            app_module._complete_workflow_publish(video_id, {"status": "FAILED"})
        self.assertEqual(self.store.get(job["job_id"])["status"], "ready")

    def test_other_workflow_publish_record_does_not_complete(self):
        video_id = "123456789012"
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="ready", video_id=video_id)
        with patch.object(app_module, "WORKFLOW_STORE", self.store):
            app_module._complete_workflow_publish(video_id, {"status": "PUBLISH_COMPLETE", "workflow_job_id": "other-job"})
        self.assertEqual(self.store.get(job["job_id"])["status"], "ready")

    def test_retention_deletes_oldest_only_after_21_api_successes(self):
        ids = [f"{i:012d}" for i in range(1, 22)]
        jobs = []
        for video_id in ids:
            job = self.store.create("link", "smart")
            jobs.append(self.store.update(job["job_id"], status="completed", video_id=video_id))
        publish_jobs = {video_id: {"status": "PUBLISH_COMPLETE"} for video_id in ids}
        with patch.object(app_module, "WORKFLOW_STORE", self.store), patch.object(app_module, "load_publish_job", side_effect=lambda video_id: publish_jobs.get(video_id, {})), patch.object(app_module, "workflow_delete_video", return_value={"deleted_job_ids": []}) as delete:
            app_module._prune_completed_workflows()
        self.assertEqual(delete.call_count, 1)
        self.assertEqual(delete.call_args.args[0], jobs[0]["job_id"])

    def test_retention_keeps_all_20_completed_videos(self):
        ids = [f"{i:012d}" for i in range(1, 21)]
        for video_id in ids:
            job = self.store.create("link", "smart")
            self.store.update(job["job_id"], status="completed", video_id=video_id)
        publish_jobs = {video_id: {"status": "PUBLISH_COMPLETE"} for video_id in ids}
        with patch.object(app_module, "WORKFLOW_STORE", self.store), patch.object(app_module, "load_publish_job", side_effect=lambda video_id: publish_jobs.get(video_id, {})), patch.object(app_module, "workflow_delete_video") as delete:
            app_module._prune_completed_workflows()
        delete.assert_not_called()

    def test_failed_job_cannot_be_manually_classified_as_published(self):
        job = self.store.create("link", "smart")
        self.store.update(job["job_id"], status="failed", video_id="123456789012")
        with patch.object(app_module, "WORKFLOW_STORE", self.store):
            with self.assertRaises(HTTPException) as caught:
                app_module.workflow_local_status(job["job_id"], app_module.VideoStatusRequest(status="published"))
        self.assertEqual(caught.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
