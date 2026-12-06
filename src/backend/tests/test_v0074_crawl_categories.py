# -*- coding: utf-8 -*-
"""v0074：分类清单接口——每个分类采到多少条，界面照着分类下手。

以前界面想知道「哪个分类有多少条」只能一页页读条目自己数（最多 500 条就截断，
真站几十个分类根本数不全）。v0074 直接在库里 ``GROUP BY`` 出全量：

1. ``store.crawl_category_totals()``：一条 SQL 把多个任务的条数 / 可下载 / 分类数
   一起算出来（任务列表每行显示用）；非法 ID 跳过，不抛；
2. ``CatalogCrawlService.categories()``：分类行 = ``category_key`` /
   ``category_name`` / ``label`` / ``total`` / ``with_media`` / ``failed`` /
   ``first_seq`` / ``harvested``，外加 ``totals``；
3. 排序照采集顺序（``first_seq``）；重名分类的 ``label`` 带 key 末尾那段；
4. **任务还在跑**：已发现的分类就算一条没采到也列出来（``harvested=false``），
   跑得久的任务能看见「42 类里采到 17 类」；
5. ``list()`` 每条任务带 ``stats``；
6. 路由 ``GET /api/downloads/crawls/{job_id}/categories`` **必须排在通配
   ``/{job_id}`` 之前**，否则会被当成任务 ID（这条是回归死线，别动路由顺序）。

全程离线：站点是本地假站点，解析层用 v0071 那套按标记工作的假 catalog。
"""

from __future__ import absolute_import

import threading
import unittest
from unittest import mock

from dupcleaner.errors import ApiError
from dupcleaner.httpapi import Api

from tests.test_v0071_crawl_jobs import CrawlCase, build_site, fake_catalog


CATEGORY_ROW_KEYS = {u"category_key", u"category_name", u"label", u"total",
                     u"with_media", u"failed", u"first_seq", u"harvested"}
TOTALS_KEYS = {u"categories", u"harvested", u"items", u"with_media",
               u"failed"}
STATS_KEYS = {u"items", u"with_media", u"categories"}

CATEGORIES = [(u"c00", u"甲类"), (u"c01", u"乙类"), (u"c02", u"丙类")]


def crawl(self, categories=None, pages=2, per_page=3, **kwargs):
    """跑一趟整站采集，回 ``(harness, job_id, expect)``。"""
    categories = categories or CATEGORIES
    expect = build_site(self.site, categories, pages=pages, per_page=per_page,
                        **kwargs)
    with fake_catalog():
        harness = self.harness()
        created = harness.create({u"url": self.site.url(u"/")})
        job_id = created[u"job"][u"job_id"]
        harness.start()
        harness.wait_final(job_id)
    return harness, job_id, expect


class TestCrawlCategoryCounts(CrawlCase):
    """分类计数与库里的条目对得上。"""

    def test_counts_match_stored_items(self):
        harness, job_id, expect = crawl(self)
        data = harness.service.categories(u"admin", job_id)
        self.assertEqual(data[u"job_id"], job_id)
        rows = data[u"categories"]
        self.assertEqual(len(rows), len(CATEGORIES))
        for row in rows:
            self.assertEqual(CATEGORY_ROW_KEYS, set(row), sorted(row))
            self.assertTrue(row[u"harvested"])
        # 顺序照采集顺序（导航里的先后），不是字母序
        self.assertEqual([row[u"category_key"] for row in rows],
                         [u"c00/100.html", u"c01/101.html", u"c02/102.html"])
        self.assertEqual([row[u"category_name"] for row in rows],
                         [name for _key, name in CATEGORIES])
        # 三个分类各 2 页 × 3 条，全部解出了地址
        self.assertEqual([row[u"total"] for row in rows], [6, 6, 6])
        self.assertEqual([row[u"with_media"] for row in rows], [6, 6, 6])
        self.assertEqual([row[u"failed"] for row in rows], [0, 0, 0])
        self.assertEqual(data[u"totals"], {
            u"categories": 3, u"harvested": 3, u"items": 18,
            u"with_media": 18, u"failed": 0})
        self.assertEqual(data[u"totals"][u"items"], expect[u"total"])
        # first_seq 递增 = 采集顺序
        seqs = [row[u"first_seq"] for row in rows]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs[0], 1)

    def test_category_without_media_is_listed_as_not_downloadable(self):
        """有一类一条地址都没解出来：照样列出，``with_media=0``。"""
        harness, job_id, _expect = crawl(self, media_missing=(u"c02",))
        rows = harness.service.categories(u"admin", job_id)[u"categories"]
        third = [row for row in rows if row[u"category_key"] == u"c02/102.html"]
        self.assertEqual(len(third), 1)
        self.assertEqual(third[0][u"total"], 6)
        self.assertEqual(third[0][u"with_media"], 0)
        self.assertEqual(third[0][u"failed"], 6)
        self.assertTrue(third[0][u"harvested"])
        totals = harness.service.categories(u"admin", job_id)[u"totals"]
        self.assertEqual(totals[u"items"], 18)
        self.assertEqual(totals[u"with_media"], 12)
        self.assertEqual(totals[u"failed"], 6)

    def test_duplicate_category_names_get_distinct_labels(self):
        """重名分类（真站实测就有）：``label`` 必须能区分，key 本来就能。"""
        harness, job_id, _expect = crawl(
            self, categories=[(u"c00", u"同名分类"), (u"c01", u"同名分类"),
                              (u"c02", u"独一份")])
        rows = harness.service.categories(u"admin", job_id)[u"categories"]
        labels = [row[u"label"] for row in rows]
        self.assertEqual(len(set(labels)), 3, labels)
        self.assertEqual(labels[2], u"独一份")        # 不重名的不加尾巴
        for row in rows[:2]:
            tail = row[u"category_key"].split(u"/")[-1]
            self.assertTrue(row[u"label"].endswith(tail + u"）"), row[u"label"])
            self.assertTrue(row[u"label"].startswith(u"同名分类（"))

    def test_queued_job_has_empty_category_list(self):
        """任务刚建还没跑：没有分类计划，回空清单（不是报错）。"""
        build_site(self.site, CATEGORIES)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            data = harness.service.categories(u"admin", job_id)
        self.assertEqual(data[u"categories"], [])
        self.assertEqual(data[u"totals"], {
            u"categories": 0, u"harvested": 0, u"items": 0,
            u"with_media": 0, u"failed": 0})

    def test_unknown_job_raises_not_found(self):
        build_site(self.site, CATEGORIES)
        with fake_catalog():
            harness = self.harness()
            with self.assertRaises(ApiError) as caught:
                harness.service.categories(u"admin", u"crawl-ffffffffffff")
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, u"NOT_FOUND")


class TestCrawlCategoriesWhileRunning(CrawlCase):
    """跑到一半：已发现的分类就算 0 条也要列出来。"""

    def test_planned_categories_show_up_before_they_are_harvested(self):
        build_site(self.site, CATEGORIES, pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            harness.start()
            service = harness.service
            gate = threading.Event()
            real = service._crawl_category
            seen = []

            def gated(job, client, settings, category, *args, **kwargs):
                seen.append(str(category.get(u"page_key") or u""))
                if len(seen) >= len(CATEGORIES):
                    gate.wait(60)          # 卡在第 3 类，留出观察窗口
                return real(job, client, settings, category, *args, **kwargs)

            service._crawl_category = gated
            try:
                harness.wait_items(job_id, 12)     # 前两类采完
                rows = service.categories(u"admin", job_id)[u"categories"]
                self.assertEqual(len(rows), len(CATEGORIES))
                self.assertEqual([row[u"harvested"] for row in rows],
                                 [True, True, False])
                self.assertEqual([row[u"total"] for row in rows], [6, 6, 0])
                self.assertEqual([row[u"with_media"] for row in rows],
                                 [6, 6, 0])
                self.assertEqual(rows[2][u"category_name"], u"丙类")
                totals = service.categories(u"admin", job_id)[u"totals"]
                self.assertEqual(totals[u"categories"], 3)
                self.assertEqual(totals[u"harvested"], 2)
                self.assertEqual(totals[u"items"], 12)
            finally:
                gate.set()
                job = harness.wait_final(job_id)
            self.assertEqual(job[u"status"], u"done")
            rows = service.categories(u"admin", job_id)[u"categories"]
            self.assertEqual([row[u"harvested"] for row in rows],
                             [True, True, True])
            self.assertEqual(service.categories(
                u"admin", job_id)[u"totals"][u"items"], 18)


class TestCrawlJobListStats(CrawlCase):
    """``list()`` 每行带 ``stats``（任务列表直接显示数量）。"""

    def test_list_rows_carry_per_job_stats(self):
        build_site(self.site, CATEGORIES, pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            first = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            harness.start()
            harness.wait_final(first)
            payload = harness.service.list(u"admin")
            rows = dict((job[u"job_id"], job) for job in payload[u"jobs"])
            self.assertIn(first, rows)
            self.assertEqual(STATS_KEYS, set(rows[first][u"stats"]))
            self.assertEqual(rows[first][u"stats"], {
                u"items": 18, u"with_media": 18, u"categories": 3})
            self.assertIn(u"defaults", payload)

    def test_stats_missing_for_job_without_items(self):
        build_site(self.site, CATEGORIES)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            job = dict((row[u"job_id"], row)
                       for row in harness.service.list(u"admin")[u"jobs"])
            self.assertEqual(job[job_id][u"stats"], {
                u"items": 0, u"with_media": 0, u"categories": 0})

    def test_store_totals_skip_invalid_ids(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id = harness.create({u"url": self.site.url(u"/")})[u"job"][
                u"job_id"]
            harness.start()
            harness.wait_final(job_id)
            store = harness.store
            stats = store.crawl_category_totals(
                [u"不是 ID", None, 123, u"../escape", job_id])
            self.assertEqual(sorted(stats), [job_id])
            self.assertEqual(store.crawl_category_totals([]), {})
            self.assertEqual(store.crawl_category_totals(None), {})


class TestCrawlCategoriesRoute(unittest.TestCase):
    """路由顺序死线：``/categories`` 不能被通配 ``/{job_id}`` 吃掉。"""

    def _first_match(self, method, path):
        api = Api(mock.Mock())
        for entry in api._routes:
            route_method, pattern, handler, _public = entry
            if route_method == method and pattern.match(path):
                return handler.__name__
        return None

    def test_categories_route_is_registered_before_generic_job(self):
        self.assertEqual(self._first_match(
            u"GET", u"/api/downloads/crawls/crawl-abc123def456/categories"),
            u"_crawl_categories")

    def test_items_and_detail_routes_still_resolve(self):
        self.assertEqual(self._first_match(
            u"GET", u"/api/downloads/crawls/crawl-abc123def456/items"),
            u"_crawl_items")
        self.assertEqual(self._first_match(
            u"GET", u"/api/downloads/crawls/crawl-abc123def456"),
            u"_crawl_detail")

    def test_import_route_is_still_post_only(self):
        self.assertEqual(self._first_match(
            u"POST", u"/api/downloads/crawls/crawl-abc123def456/import"),
            u"_crawl_import")
        self.assertIsNone(self._first_match(
            u"GET", u"/api/downloads/crawls/crawl-abc123def456/import"))


if __name__ == u"__main__":     # pragma: no cover
    unittest.main()