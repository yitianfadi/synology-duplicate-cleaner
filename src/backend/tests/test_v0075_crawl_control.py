# -*- coding: utf-8 -*-
"""v0075：采集任务的暂停 / 继续 / 删除，与下载组的来源标记 + 一键清空。

1. 暂停 / 继续：新状态 ``paused``。暂停保留进度与已采条目，重启后**保持暂停**
   （跟 v0074 的「停机中断 → 自动续」区分开）；继续靠断点续采接着翻。
2. 删除采集任务：连同已采条目一起删；在跑 / 排队的也能删（先取消），
   ``deleted`` 标记堵住「收尾线程把记录写回去」的复活竞态。
3. 来源标记：「采集 → 按分类导入」建的下载组带
   ``source={crawl_job_id, category_key, category_name}``；手工提交的组没有这个键。
4. 一键清空组：先取消未结束的任务（等取消落地再删），再删记录，最后删已下载
   文件（用户拍板：直接删、不进回收站，界面确认框要写明不可恢复）。
"""

from __future__ import absolute_import

import os
import time
import unittest

from dupcleaner import downloads as downloads_module
from dupcleaner.crawls import STATUS_PAUSED
from dupcleaner.errors import ApiError

from tests.test_v0051_downloads import DownloadHarness, FakeCdn
from tests.test_v0071_crawl_jobs import CrawlCase, build_site, fake_catalog

CATEGORIES = [(u"c00", u"甲类"), (u"c01", u"乙类")]


def wait_status(service, job_id, status, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = service._get(job_id)
        if job.status == status:
            return job
        time.sleep(0.02)
    raise AssertionError(u"任务没在 %.0fs 内变成 %s" % (timeout, status))


class ControlCase(CrawlCase):
    def slow_job(self, harness):
        created = harness.create({u"url": self.site.url(u"/")})
        job_id = created[u"job"][u"job_id"]
        harness.start()
        harness.wait_items(job_id, 3)
        return job_id


class TestCrawlPauseResume(ControlCase):

    def test_pause_running_job_keeps_items(self):
        build_site(self.site, CATEGORIES, pages=3, per_page=3)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.2,
                                             u"crawl_page_delay_max": 0.2})
            job_id = self.slow_job(harness)
            out = harness.service.pause(u"admin", job_id)
            # 在跑的任务：状态还是 running，进度里先挂「正在暂停」（跟取消一个口径）
            self.assertEqual(out[u"job"][u"progress"][u"status"], u"pausing")
            job = wait_status(harness.service, job_id, STATUS_PAUSED)
            self.assertGreater(harness.store.count_crawl_items(job_id), 0)
            self.assertEqual(job.progress[u"stopped_by"], u"paused")
            self.assertEqual(job.progress[u"stopped_label"], u"已暂停")
            self.assertIn(u"暂停", job.message)
            self.assertNotIn(job.status, downloads_module.FINAL_STATUSES)

    def test_pause_queued_job_never_starts(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            out = harness.service.pause(u"admin", job_id)
            self.assertEqual(out[u"job"][u"status"], STATUS_PAUSED)
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)
            harness.start()
            time.sleep(0.6)
            self.assertEqual(harness.service._get(job_id).status, STATUS_PAUSED)
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)

    def test_resume_continues_from_breakpoint(self):
        expect = build_site(self.site, CATEGORIES, pages=3, per_page=2)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.15,
                                             u"crawl_page_delay_max": 0.15})
            job_id = self.slow_job(harness)
            harness.service.pause(u"admin", job_id)
            wait_status(harness.service, job_id, STATUS_PAUSED)
            self.assertLess(harness.store.count_crawl_items(job_id),
                            expect[u"total"])
            harness.service.resume(u"admin", job_id)
            self.assertEqual(harness.service._get(job_id).status, u"queued")
            final = harness.wait_final(job_id)
            self.assertEqual(final[u"status"], u"done")
            self.assertEqual(final[u"progress"][u"items_found"],
                             expect[u"total"])
            self.assertEqual(harness.store.count_crawl_items(job_id),
                             expect[u"total"])
            keys = harness.store.crawl_item_keys(job_id)
            self.assertEqual(len(keys), len(set(keys)))

    def test_paused_job_stays_paused_after_restart(self):
        build_site(self.site, CATEGORIES, pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.15,
                                             u"crawl_page_delay_max": 0.15})
            job_id = self.slow_job(harness)
            harness.service.pause(u"admin", job_id)
            wait_status(harness.service, job_id, STATUS_PAUSED)
            kept = harness.store.count_crawl_items(job_id)
            child = harness.spawn()
            self.harnesses.append(child)
            self.assertEqual(child.job(job_id)[u"status"], STATUS_PAUSED)
            child.start()
            time.sleep(0.6)
            self.assertEqual(child.service._get(job_id).status, STATUS_PAUSED)
            self.assertEqual(child.store.count_crawl_items(job_id), kept)
            child.service.resume(u"admin", job_id)
            self.assertEqual(child.wait_final(job_id)[u"status"], u"done")

    def test_resume_requires_paused_status(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            with self.assertRaises(ApiError) as caught:
                harness.service.resume(u"admin", job_id)
            self.assertEqual(caught.exception.code, u"CRAWL_NOT_PAUSED")
            harness.start()
            harness.wait_final(job_id)
            with self.assertRaises(ApiError):
                harness.service.resume(u"admin", job_id)

    def test_pause_finished_job_rejected(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id, _job = self.run_to_end(
                harness, {u"url": self.site.url(u"/")})
            with self.assertRaises(ApiError) as caught:
                harness.service.pause(u"admin", job_id)
            self.assertEqual(caught.exception.code, u"CRAWL_FINISHED")


class TestCrawlDelete(ControlCase):

    def test_delete_finished_job_removes_items(self):
        build_site(self.site, CATEGORIES, pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id, _job = self.run_to_end(
                harness, {u"url": self.site.url(u"/")})
            self.assertEqual(harness.store.count_crawl_items(job_id), 8)
            out = harness.service.delete(u"admin", job_id)
            self.assertTrue(out[u"ok"])
            self.assertFalse(out[u"cancelled"])
            self.assertIsNone(harness.store.load_crawl_job(job_id))
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)
            listed = [job[u"job_id"]
                      for job in harness.service.list(u"admin")[u"jobs"]]
            self.assertNotIn(job_id, listed)

    def test_delete_running_job_does_not_come_back(self):
        build_site(self.site, CATEGORIES, pages=3, per_page=3)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.2,
                                             u"crawl_page_delay_max": 0.2})
            job_id = self.slow_job(harness)
            out = harness.service.delete(u"admin", job_id)
            self.assertTrue(out[u"cancelled"])
            self.assertIsNone(harness.store.load_crawl_job(job_id))
            time.sleep(1.2)
            self.assertIsNone(harness.store.load_crawl_job(job_id))
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)

    def test_delete_paused_job(self):
        build_site(self.site, CATEGORIES, pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.15,
                                             u"crawl_page_delay_max": 0.15})
            job_id = self.slow_job(harness)
            harness.service.pause(u"admin", job_id)
            wait_status(harness.service, job_id, STATUS_PAUSED)
            harness.service.delete(u"admin", job_id)
            self.assertIsNone(harness.store.load_crawl_job(job_id))
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)

    def test_delete_unknown_job_raises(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            with self.assertRaises(ApiError) as caught:
                harness.service.delete(u"admin", u"crawl-ffffffffffff")
        self.assertEqual(caught.exception.status, 404)


class PurgeCase(unittest.TestCase):

    def setUp(self):
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.cleanup()
        self.harnesses = []

    def harness(self, start=True):
        harness = DownloadHarness()
        self.harnesses.append(harness)
        if not start:
            try:
                harness.service.shutdown(timeout=1)
            except Exception:
                pass
        return harness


class TestGroupSource(PurgeCase):

    def test_create_without_source_has_no_key(self):
        harness = self.harness()
        cdn = FakeCdn().start()
        self.addCleanup(cdn.stop)
        url = cdn.put(u"/a.bin", b"x" * 2048)
        out = harness.service.create(u"admin", {u"urls": [url]})
        self.assertNotIn(u"source", out[u"group"])

    def test_create_with_source_is_stored(self):
        harness = self.harness()
        cdn = FakeCdn().start()
        self.addCleanup(cdn.stop)
        url = cdn.put(u"/b.bin", b"y" * 2048)
        source = {u"crawl_job_id": u"crawl-abc123def456",
                  u"category_key": u"cat/alpha.html",
                  u"category_name": u"甲类"}
        out = harness.service.create(u"admin",
                                     {u"urls": [url], u"source": source})
        saved = out[u"group"].get(u"source") or {}
        self.assertEqual(saved.get(u"crawl_job_id"), source[u"crawl_job_id"])
        self.assertEqual(saved.get(u"category_key"), source[u"category_key"])
        self.assertEqual(saved.get(u"category_name"), source[u"category_name"])

    def test_list_groups_filters_by_source(self):
        harness = self.harness()
        cdn = FakeCdn().start()
        self.addCleanup(cdn.stop)
        plain = cdn.put(u"/plain.bin", b"p" * 1024)
        tagged = cdn.put(u"/tagged.bin", b"t" * 1024)
        harness.service.create(u"admin", {u"urls": [plain]})
        harness.service.create(
            u"admin", {u"urls": [tagged],
                       u"source": {u"crawl_job_id": u"crawl-111111111111",
                                  u"category_key": u"cat/beta.html",
                                  u"category_name": u"乙类"}})
        self.assertEqual(len(harness.service.list_groups()[u"groups"]), 2)
        by_job = harness.service.list_groups(
            crawl_job_id=u"crawl-111111111111")[u"groups"]
        self.assertEqual(len(by_job), 1)
        self.assertEqual(by_job[0].get(u"source", {}).get(u"category_key"),
                         u"cat/beta.html")
        by_key = harness.service.list_groups(
            category_key=u"cat/beta.html")[u"groups"]
        self.assertEqual(len(by_key), 1)
        self.assertEqual(harness.service.list_groups(
            crawl_job_id=u"crawl-000000000000")[u"groups"], [])


class TestPurgeGroup(PurgeCase):

    def test_purge_deletes_records_and_files(self):
        harness = self.harness()
        cdn = FakeCdn().start()
        self.addCleanup(cdn.stop)
        payload = b"z" * 4096
        urls = [cdn.put(u"/one.bin", payload), cdn.put(u"/two.bin", payload)]
        out = harness.service.create(u"admin", {
            u"urls": urls,
            u"source": {u"crawl_job_id": u"crawl-222222222222",
                       u"category_key": u"cat/alpha.html",
                       u"category_name": u"甲类"}})
        group_id = out[u"group"][u"group_id"]
        job_ids = list(out[u"group"][u"job_ids"])
        paths = []
        for job_id in job_ids:
            harness.wait(job_id)
            path = harness.service.get(job_id).snapshot().get(u"output_path")
            if path:
                paths.append(path)
        self.assertTrue(paths)
        for path in paths:
            self.assertTrue(os.path.isfile(path), path)
        result = harness.service.purge_group(group_id)
        self.assertEqual(result[u"deleted"], len(paths))
        self.assertEqual(result[u"files_removed"], len(paths))
        self.assertEqual(result[u"skipped"], [])
        for path in paths:
            self.assertFalse(os.path.isfile(path), path)
        for job_id in job_ids:
            self.assertIsNone(harness.store.load_download_job(job_id))

    def test_purge_without_delete_files_keeps_files(self):
        harness = self.harness()
        cdn = FakeCdn().start()
        self.addCleanup(cdn.stop)
        url = cdn.put(u"/keep.bin", b"k" * 4096)
        out = harness.service.create(u"admin", {u"urls": [url]})
        job_id = out[u"jobs"][0][u"job_id"]
        harness.wait(job_id)
        path = harness.service.get(job_id).snapshot().get(u"output_path")
        self.assertTrue(path and os.path.isfile(path))
        result = harness.service.purge_group(out[u"group"][u"group_id"],
                                             delete_files=False)
        self.assertEqual(result[u"deleted"], 1)
        self.assertEqual(result[u"files_removed"], 0)
        self.assertTrue(os.path.isfile(path))

    def test_purge_cancels_queued_jobs_first(self):
        harness = self.harness(start=False)
        out = harness.service.create(
            u"admin", {u"urls": [u"http://127.0.0.1/x"]})
        result = harness.service.purge_group(out[u"group"][u"group_id"])
        self.assertEqual(result[u"cancelled"], len(out[u"group"][u"job_ids"]))
        self.assertEqual(result[u"deleted"], len(out[u"group"][u"job_ids"]))
        self.assertEqual(result[u"skipped"], [])

    def test_purge_unknown_group_raises(self):
        harness = self.harness(start=False)
        with self.assertRaises(ApiError) as caught:
            harness.service.purge_group(u"dlgrp-ffffffffffff")
        self.assertEqual(caught.exception.status, 404)


if __name__ == u"__main__":
    unittest.main()