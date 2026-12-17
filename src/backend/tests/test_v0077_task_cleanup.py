# -*- coding: utf-8 -*-
"""v0077：三处任务清理修复的回归。

1. 采集任务列表统计不再对所有任务做大 GROUP BY：新增 ``store.crawl_job_stats``
   只聚合单个任务；终态任务的存量在 ``_finish`` 落库，列表直接读。
2. 字幕「清空已完成」改成**清到空为止**：终态任务多于 ``SUBTITLE_CLEAR_MAX``
   时一次也能清完（以前只删一批，剩下的还挂着）。
3. 失败任务可批量删除：``delete_failures`` 按分类 / 全部删，路由
   ``POST /api/subtitles/failures/delete``。
"""

from __future__ import absolute_import

import time
import unittest
from unittest import mock

from tests.helpers import Harness
from tests.test_subtitles import SubtitleTestBase
from tests.test_v0069_subtitle_delete import make_final_job
from tests.test_v0071_crawl_jobs import CrawlCase

from dupcleaner import config, subtitles
from dupcleaner.errors import ApiError
from dupcleaner.httpapi import Api


# ----------------------------------------------------------------------
# 修复 1：单任务统计
# ----------------------------------------------------------------------
class CrawlJobStatsTest(unittest.TestCase):
    def setUp(self):
        self.harness = Harness()
        self.store = self.harness.services.store

    def tearDown(self):
        self.harness.cleanup()

    def test_counts_items_with_media_and_categories(self):
        job = "crawl-aaaaaaaa0001"
        self.store.add_crawl_item(job, 0, {
            "category_key": "catA", "media_url": "http://x/a.m3u8"})
        self.store.add_crawl_item(job, 1, {
            "category_key": "catB", "media_url": u""})
        self.store.add_crawl_item(job, 2, {
            "category_key": "catA", "media_url": "http://x/b.m3u8"})
        self.assertEqual(
            self.store.crawl_job_stats(job),
            {"items": 3, "with_media": 2, "categories": 2})

    def test_empty_job_is_zeros(self):
        self.assertEqual(
            self.store.crawl_job_stats("crawl-bbbbbbbb0002"),
            {"items": 0, "with_media": 0, "categories": 0})

    def test_only_this_job_is_counted(self):
        self.store.add_crawl_item("crawl-cccccccc0003", 0,
                                  {"category_key": "k", "media_url": "m"})
        self.store.add_crawl_item("crawl-dddddddd0004", 0,
                                  {"category_key": "k", "media_url": "m"})
        self.assertEqual(
            self.store.crawl_job_stats("crawl-cccccccc0003"),
            {"items": 1, "with_media": 1, "categories": 1})

    def test_invalid_id_raises(self):
        with self.assertRaises(ApiError):
            self.store.crawl_job_stats(u"有 空格 ID")


class CrawlStatsBackfillTest(CrawlCase):
    """终态任务没有存量统计时，列表要现算回填。

    回归一个真实 bug：`_new_progress` 曾带 `stats` 全 0 默认值，把「还没算过」
    伪装成「算过且为 0」，终态任务的懒回填永远不触发，列表一直显示 0。
    """

    def test_done_job_backfills_when_no_stored_stats(self):
        harness = self.harness()
        job_id = "crawl-backfill0001"
        now = time.time()
        harness.store.save_crawl_job(job_id, {
            "job_id": job_id, "status": "done",
            "url": "http://127.0.0.1:1/", "scope": "site",
            "categories": [], "resolve": True, "max_pages": None,
            "max_items": None, "user": "admin", "message": u"采集完成",
            "error_code": "", "error_message": "",
            "created_epoch": now - 100, "started_epoch": now - 90,
            "finished_epoch": now - 50, "updated_epoch": now - 50,
            "pacing": {},
            # 故意不带 stats —— 模拟升级前的老任务
            "progress": {"status": "done", "items_found": 5},
        })
        for seq in range(5):
            harness.store.add_crawl_item(job_id, seq, {
                "category_key": "k%d" % (seq % 2),
                "category_name": u"分类%d" % (seq % 2),
                "page_no": 0, "item_id": "i%d" % seq,
                "title": u"条目%d" % seq,
                "media_url": ("http://127.0.0.1:1/m%d" % seq) if seq else u"",
                "media_kind": "hls" if seq else u"",
                "error": u"", "discovered_epoch": now - 60 + seq,
            })
        # 重启语义：新实例从库里加载；终态任务无存量统计 → 现算回填
        child = harness.spawn()
        rows = dict((row["job_id"], row)
                    for row in child.service.list("admin")["jobs"])
        self.assertIn(job_id, rows)
        self.assertEqual(rows[job_id]["stats"],
                         {"items": 5, "with_media": 4, "categories": 2})


# ----------------------------------------------------------------------
# 修复 2：清空已完成清到空为止
# ----------------------------------------------------------------------
class SubtitleClearBeyondCapTest(SubtitleTestBase):
    def test_clear_removes_more_than_one_batch(self):
        total = config.SUBTITLE_CLEAR_MAX + 5      # 超过单批上限
        for _ in range(total):
            make_final_job(self.service, subtitles.STATUS_DONE)
        done_before = sum(1 for job in self.service._jobs.values()
                          if job.status == subtitles.STATUS_DONE)
        self.assertEqual(done_before, total)
        result = self.service.clear_finished("admin", scope="done")
        self.assertEqual(result["matched"], total)
        self.assertEqual(result["affected"], total)
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(
            sum(1 for job in self.service._jobs.values()
                if job.status == subtitles.STATUS_DONE), 0)

    def test_clear_done_keeps_failed_and_cancelled(self):
        make_final_job(self.service, subtitles.STATUS_DONE)
        make_final_job(self.service, subtitles.STATUS_FAILED)
        make_final_job(self.service, subtitles.STATUS_CANCELLED)
        result = self.service.clear_finished("admin", scope="done")
        self.assertEqual(result["affected"], 1)
        self.assertEqual(result["remaining"], 0)
        statuses = sorted(job.status for job in self.service._jobs.values())
        self.assertEqual(statuses, [subtitles.STATUS_CANCELLED,
                                    subtitles.STATUS_FAILED])


# ----------------------------------------------------------------------
# 修复 3：失败任务批量删除
# ----------------------------------------------------------------------
class SubtitleDeleteFailuresTest(SubtitleTestBase):
    def _failed(self, category):
        job = make_final_job(self.service, subtitles.STATUS_FAILED)
        job.failure_category = category
        return job

    def test_delete_by_category_only_touches_that_category(self):
        timeout_1 = self._failed("timeout")
        timeout_2 = self._failed("timeout")
        network = self._failed("network")
        done = make_final_job(self.service, subtitles.STATUS_DONE)
        result = self.service.delete_failures("admin", category="timeout")
        self.assertEqual(result["selected"], 2)
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["remaining"], 0)
        self.assertNotIn(timeout_1.job_id, self.service._jobs)
        self.assertNotIn(timeout_2.job_id, self.service._jobs)
        self.assertIn(network.job_id, self.service._jobs)
        self.assertIn(done.job_id, self.service._jobs)

    def test_delete_all_failures(self):
        self._failed("timeout")
        self._failed("network")
        self._failed("no_speech")
        done = make_final_job(self.service, subtitles.STATUS_DONE)
        result = self.service.delete_failures("admin")
        self.assertEqual(result["selected"], 3)
        self.assertEqual(result["deleted"], 3)
        self.assertEqual(result["remaining"], 0)
        self.assertIn(done.job_id, self.service._jobs)

    def test_delete_skips_running_jobs(self):
        failed = self._failed("timeout")
        running = subtitles.SubtitleJob(
            subtitles.make_job_id(),
            self.service.config.data_dir + "/run.mp4",
            "auto", False, "zh", "admin")
        running.status = subtitles.STATUS_RUNNING
        self.service._register_job(running, enqueue=False)
        result = self.service.delete_failures(
            "admin", job_ids=[failed.job_id, running.job_id])
        self.assertEqual(result["selected"], 2)
        self.assertEqual(result["deleted"], 1)     # 进行中的不删
        self.assertIn(running.job_id, self.service._jobs)

    def test_invalid_category_raises(self):
        with self.assertRaises(ApiError):
            self.service.delete_failures("admin", category=u"瞎写的分类")


class SubtitleFailuresDeleteRouteTest(unittest.TestCase):
    """路由死线：``failures/delete`` 不能被通配 ``/{job_id}`` 吃掉。"""

    def _first_match(self, method, path):
        api = Api(mock.Mock())
        for entry in api._routes:
            route_method, pattern, handler, _public = entry
            if route_method == method and pattern.match(path):
                return handler.__name__
        return None

    def test_delete_route_registered(self):
        self.assertEqual(
            self._first_match("POST", "/api/subtitles/failures/delete"),
            "_subtitle_failures_delete")


if __name__ == "__main__":
    unittest.main()
