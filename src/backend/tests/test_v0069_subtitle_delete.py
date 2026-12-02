# -*- coding: utf-8 -*-
"""v0069：字幕任务删除（已完成/失败/已取消）+ 人读时间格式统一。

覆盖：
- 删除已完成任务：保留写回视频旁的字幕文件，只删记录/任务目录；
- 删除失败/已取消任务、clear_finished 的 done / failed / failed_cancelled 范围；
- 进行中任务拒绝删除、未知任务、非法范围；
- 批次/批次组记录同步裁剪（组视图不再虚增 missing）；
- snapshot.deletable；
- timeutil.display_time 与 CSV 导出的时间格式（YYYY-MM-DD HH:mm:ss）。
"""

import os
import time
import unittest

from tests.helpers import Harness, WebServer
from tests.test_subtitles import SubtitleTestBase

from dupcleaner import config, subtitles, timeutil
from dupcleaner.errors import ApiError


def make_final_job(service, status, path=None, batch_id=None, group_id=None):
    """在服务内存里造一个终态字幕任务（不跑 worker）。"""
    job = subtitles.SubtitleJob(
        subtitles.make_job_id(),
        path or os.path.join(service.config.data_dir, "movie.mp4"),
        "auto", False, "zh", "admin",
        batch_id=batch_id, group_id=group_id)
    job.status = status
    job.stage = "write"
    job.progress = 100
    job.started_epoch = job.created_epoch
    job.finished_epoch = time.time()
    if status == subtitles.STATUS_FAILED:
        job.error = {"code": "TIMEOUT", "message": u"云端请求超时"}
        job.failure_category = "timeout"
        job.retryable = True
    service._register_job(job, enqueue=False)
    return job


class SubtitleDeleteDoneTest(SubtitleTestBase):
    """真实跑一个任务到 done：删除后视频旁字幕必须还在。"""

    def test_delete_done_keeps_sidecar_subtitle(self):
        video = self.make_video("delete-me.mp4", duration=30.0)
        job = self.submit(video)
        finished = self.wait_job(job["job_id"])
        self.assertEqual(finished["status"], "done")
        sidecar = [item["path"] for item in finished.get("outputs") or []
                   if item.get("path")]
        self.assertTrue(sidecar, "done 任务应写回视频旁字幕")
        self.assertTrue(os.path.isfile(sidecar[0]))
        job_dir = self.service._job_dir(job["job_id"])
        self.assertTrue(os.path.isdir(job_dir))

        result = self.service.delete_jobs("admin", [job["job_id"]])
        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertTrue(os.path.isfile(sidecar[0]),
                        "删除任务记录不得删除视频旁字幕文件")
        self.assertFalse(os.path.isdir(job_dir), "任务目录应被清理")
        self.assertNotIn(job["job_id"], self.service._jobs)
        self.assertIsNone(
            self.harness.services.store.load_subtitle_job(job["job_id"]))
        with self.assertRaises(ApiError) as ctx:
            self.service.get(job["job_id"])
        self.assertEqual(ctx.exception.code, "NOT_FOUND")

    def test_snapshot_deletable_flag(self):
        video = self.make_video("deletable.mp4", duration=30.0)
        job = self.submit(video)
        self.wait_job(job["job_id"])
        snapshot = self.service.get(job["job_id"])
        self.assertTrue(snapshot.get("deletable"))
        queued = self.submit(self.make_video("queued.mp4", duration=30.0))
        self.assertFalse(self.service.get(queued["job_id"]).get("deletable"))


class SubtitleDeleteApiTest(unittest.TestCase):
    def setUp(self):
        self.harness = Harness()
        self.service = self.harness.services.subtitles
        self.web = WebServer(self.harness).start()
        self.client = self.web.client
        self.csrf = self.client.login()

    def tearDown(self):
        try:
            self.web.stop()
        finally:
            self.harness.cleanup()

    def _post(self, path, body):
        return self.client.json("POST", path, body, csrf=self.csrf)

    def test_delete_job_via_batch_actions(self):
        job = make_final_job(self.service, subtitles.STATUS_DONE)
        status, _headers, payload = self._post(
            "/api/subtitles/batch-actions",
            {"job_ids": [job.job_id], "action": "delete"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["succeeded"], 1)
        self.assertNotIn(job.job_id, self.service._jobs)

    def test_delete_rejects_active_job(self):
        job = make_final_job(self.service, subtitles.STATUS_DONE)
        active = subtitles.SubtitleJob(
            subtitles.make_job_id(), os.path.join(self.service.config.data_dir, "q.mp4"),
            "auto", False, "zh", "admin")
        self.service._register_job(active, enqueue=False)
        for status_value in (subtitles.STATUS_QUEUED, subtitles.STATUS_RUNNING,
                             subtitles.STATUS_TRANSLATING, subtitles.STATUS_PAUSED):
            active.status = status_value
            result = self.service.delete_jobs("admin", [active.job_id])
            self.assertEqual(result["succeeded"], 0)
            self.assertIn(u"尚未结束", result["results"][0]["message"])
        # 终态任务仍可删
        self.assertEqual(
            self.service.delete_jobs("admin", [job.job_id])["succeeded"], 1)

    def test_delete_unknown_job(self):
        result = self.service.delete_jobs(
            "admin", ["sub-20260101-000000-abcdef"])
        self.assertEqual(result["succeeded"], 0)
        self.assertIn(u"不存在", result["results"][0]["message"])

    def test_clear_finished_scopes(self):
        done_1 = make_final_job(self.service, subtitles.STATUS_DONE)
        done_2 = make_final_job(self.service, subtitles.STATUS_DONE)
        failed = make_final_job(self.service, subtitles.STATUS_FAILED)
        cancelled = make_final_job(self.service, subtitles.STATUS_CANCELLED)

        result = self.service.clear_finished("admin", scope="failed")
        self.assertEqual(result["affected"], 1)
        self.assertNotIn(failed.job_id, self.service._jobs)
        self.assertIn(done_1.job_id, self.service._jobs)
        self.assertIn(cancelled.job_id, self.service._jobs)

        result = self.service.clear_finished("admin", scope="failed_cancelled")
        self.assertEqual(result["affected"], 1)
        self.assertNotIn(cancelled.job_id, self.service._jobs)
        self.assertIn(done_1.job_id, self.service._jobs)

        result = self.service.clear_finished("admin", scope="done")
        self.assertEqual(result["affected"], 2)
        self.assertNotIn(done_1.job_id, self.service._jobs)
        self.assertNotIn(done_2.job_id, self.service._jobs)
        self.assertEqual(result["counts"].get("done"), 0)

    def test_clear_finished_default_scope_is_all_finished(self):
        done = make_final_job(self.service, subtitles.STATUS_DONE)
        failed = make_final_job(self.service, subtitles.STATUS_FAILED)
        queued = subtitles.SubtitleJob(
            subtitles.make_job_id(),
            os.path.join(self.service.config.data_dir, "queued.mp4"),
            "auto", False, "zh", "admin")
        self.service._register_job(queued, enqueue=False)
        result = self.service.clear_finished("admin")
        self.assertEqual(result["affected"], 2)
        self.assertNotIn(done.job_id, self.service._jobs)
        self.assertNotIn(failed.job_id, self.service._jobs)
        self.assertIn(queued.job_id, self.service._jobs)

    def test_invalid_scope_returns_400(self):
        status, _headers, payload = self._post(
            "/api/subtitles/clear-finished", {"scope": "nope"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "INVALID_ARGUMENT")

    def test_clear_finished_empty_is_noop(self):
        status, _headers, payload = self._post(
            "/api/subtitles/clear-finished", {"scope": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["affected"], 0)

    def test_audit_written(self):
        job = make_final_job(self.service, subtitles.STATUS_DONE)
        self.service.delete_jobs("admin", [job.job_id])
        actions = [entry.get("action")
                   for entry in self.harness.services.store.read_audit(limit=50)]
        self.assertIn("subtitle_delete", actions)

    def test_batch_and_group_records_pruned(self):
        batch_id = "bat-20260101-000000-abcdef"
        group_id = "grp-20260101-000000-abcdef"
        job = make_final_job(self.service, subtitles.STATUS_DONE,
                             batch_id=batch_id, group_id=group_id)
        self.service._save_batch_record({
            "batch_id": batch_id, "group_id": group_id,
            "job_ids": [job.job_id], "options": {}})
        self.service._save_group_record({
            "group_id": group_id, "batch_ids": [batch_id],
            "job_ids": [job.job_id]})
        self.service.delete_jobs("admin", [job.job_id])
        self.assertFalse(os.path.exists(self.service._batch_json(batch_id)))
        self.assertFalse(os.path.exists(self.service._group_json(group_id)))


class DisplayTimeTest(unittest.TestCase):
    def test_display_time_formats(self):
        self.assertEqual(timeutil.display_time(1700000000),
                         timeutil.display_time("2023-11-14T22:13:20+00:00"))
        self.assertRegex(timeutil.display_time(1700000000),
                         r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(timeutil.display_time(None), "")
        self.assertEqual(timeutil.display_time(""), "")
        self.assertNotIn("T", timeutil.display_time(
            timeutil.iso_local(1700000000)))

    def test_failures_export_uses_display_format(self):
        harness = Harness()
        try:
            service = harness.services.subtitles
            job = make_final_job(service, subtitles.STATUS_FAILED)
            rows = service.failures_export_rows()
            self.assertEqual(len(rows), 1)
            self.assertRegex(rows[0]["created_at"],
                             r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
            self.assertNotIn("T", rows[0]["finished_at"])
            self.assertEqual(rows[0]["job_id"], job.job_id)
        finally:
            harness.cleanup()


if __name__ == "__main__":
    unittest.main()
