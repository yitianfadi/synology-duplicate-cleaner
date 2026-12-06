# -*- coding: utf-8 -*-
"""v0074：采集的**停止语义**与**断点续跑粒度**。

两件事，都是实测出来的坑：

1. **停机不取消**（v0074 前：DSM 停套件 / 升级会 SIGTERM → 正在跑的采集任务被标
   「已取消」，用户以为还在跑）。现在停机走「中断」：进度留在库里、状态回
   ``queued``，重启后自动接着跑；用户点「取消」才是终态。
2. **断点续到断页**（v0074 前：续跑按「整个分类」为单位，断在某一类中间时这一类
   从第一页重翻、翻到「全是见过的」就收工，断点之后的页再也没人采——实测 3 类
   × 3 页的站点只拿到 14/18 条）。现在 cursor 里存的断点页会被接着翻：断点那一页
   重翻一遍（逐条入库 + ``INSERT OR IGNORE``，不会重复），然后继续往后的页。

死线：
- 断在分类中间 → 续跑后条目**一条不缺**、不重复，页号也不串位；
- 断点页抓不下来 → 退回这一类第一页从头来，不整站失败；
- cursor 属于别的分类 → 不当断点用；
- 停机中断 → 任务回队列、条目保留、**不**被清理；显式取消仍是终态。
"""

from __future__ import absolute_import

import time
import unittest

from tests.test_v0071_crawl_jobs import (CrawlCase, build_site, fake_catalog)


CATEGORIES = [(u"c00", u"甲类"), (u"c01", u"乙类"), (u"c02", u"丙类")]


class _Killed(BaseException):
    """模拟进程被一刀砍掉（不落 finally，跟 v0071 那套一致）。"""


def crash_on_page(service, harness, key, when, job):
    """把 ``_harvest`` 换成「采到第 ``when`` 页就抛 ``_Killed``」的桩。"""
    real = service._harvest
    seen = []

    def harvest(job_, client, settings, fetched, body, cat_key, name, *args,
                **kwargs):
        seen.append(cat_key)
        if cat_key == key and len(seen) == when:
            harness.service._persist(job, force=True)
            raise _Killed()
        return real(job_, client, settings, fetched, body, cat_key, name,
                    *args, **kwargs)

    service._harvest = harvest
    return seen


def page_map(store, job_id):
    """``{category_key: [页号, ...]}``（按入库顺序）。"""
    out = {}
    for row in store.list_crawl_items(job_id, limit=500):
        out.setdefault(row[u"category_key"], []).append(row[u"page_no"])
    return dict((key, sorted(pages)) for key, pages in out.items())


class TestCrawlResumeFromBreakpoint(CrawlCase):
    """断在分类中间：续跑要把这一类剩下的页采完。"""

    def test_mid_category_break_completes_without_loss(self):
        expect = build_site(self.site, CATEGORIES, pages=3, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            harness.service._persist(job, force=True)
            # 第 1 类的第 2 页正采着就被砍
            crash_on_page(harness.service, harness, u"c00/100.html", 2, job)
            try:
                harness.service._execute(job)
            except _Killed:
                pass
            broken = harness.store.load_crawl_job(job_id)
            self.assertEqual(broken[u"status"], u"running")
            self.assertEqual(broken[u"progress"][u"items_found"], 2)
            cursor = broken[u"progress"][u"cursor"]
            self.assertEqual(cursor[u"category_index"], 0)
            self.assertEqual(cursor[u"page_no"], 2)

            child = harness.spawn()
            self.harnesses.append(child)
            child.start()
            final = child.wait_final(job_id)
            progress = final[u"progress"]
            self.assertEqual(final[u"status"], u"done")
            self.assertEqual(progress[u"items_found"], expect[u"total"])
            self.assertEqual(child.store.count_crawl_items(job_id),
                             expect[u"total"])
            # 一条不缺：三个分类各 3 页、每页 2 条
            self.assertEqual(page_map(child.store, job_id), {
                u"c00/100.html": [1, 1, 2, 2, 3, 3],
                u"c01/101.html": [1, 1, 2, 2, 3, 3],
                u"c02/102.html": [1, 1, 2, 2, 3, 3]})
            keys = child.store.crawl_item_keys(job_id)
            self.assertEqual(len(keys), len(set(keys)), u"续跑不该有重复条目")
            # 分类计数也对得上（导入下载组靠这个）
            groups = dict((str(g[u"category_key"]), g)
                          for g in child.store.crawl_item_groups(job_id))
            self.assertEqual([groups[key][u"total"] for key in sorted(groups)],
                             [6, 6, 6])

    def test_dead_breakpoint_falls_back_to_first_page(self):
        """断点页没了（站点改版 / 页面被撤）：退回这一类第一页，不整站失败。"""
        two = CATEGORIES[:2]
        expect = build_site(self.site, two, pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            # 手工造一个「断在一个已经不存在的页上」的游标
            progress = job.progress
            progress[u"categories"] = [
                {u"page_key": u"c00/100.html", u"name": u"甲类",
                 u"url": self.site.url(u"/c00/100.html")},
                {u"page_key": u"c01/101.html", u"name": u"乙类",
                 u"url": self.site.url(u"/c01/101.html")}]
            progress[u"cursor"] = {
                u"category_index": 0, u"page_no": 3,
                u"url": self.site.url(u"/gone/999.html")}
            progress[u"items_found"] = 0
            harness.service._persist(job, force=True)

            child = harness.spawn()
            self.harnesses.append(child)
            child.start()
            final = child.wait_final(job_id)
            self.assertEqual(final[u"status"], u"done")
            self.assertEqual(final[u"progress"][u"items_found"], expect[u"total"])
            # 回退后页号从 1 重新数（不会串成 0）
            self.assertEqual(page_map(child.store, job_id), {
                u"c00/100.html": [1, 1, 2, 2],
                u"c01/101.html": [1, 1, 2, 2]})

    def test_stale_cursor_index_is_ignored(self):
        """游标的分类序号跟计划对不上（脏数据 / 计划变过）：不当断点用。"""
        expect = build_site(self.site, CATEGORIES[:2], pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            progress = job.progress
            progress[u"categories"] = [
                {u"page_key": u"c00/100.html", u"name": u"甲类",
                 u"url": self.site.url(u"/c00/100.html")},
                {u"page_key": u"c01/101.html", u"name": u"乙类",
                 u"url": self.site.url(u"/c01/101.html")}]
            # 序号超出计划：起跑位置被夹到最后一个分类，但断点序号对不上，
            # 这一类就从自己的第一页老老实实翻（不能拿别人的断点页当起点）
            progress[u"cursor"] = {
                u"category_index": 9, u"page_no": 2,
                u"url": self.site.url(u"/c01/101-2.html")}
            harness.service._persist(job, force=True)

            child = harness.spawn()
            self.harnesses.append(child)
            child.start()
            final = child.wait_final(job_id)
            self.assertEqual(final[u"status"], u"done")
            # 起跑位置被夹到最后一个分类（序号 9 → 1），断点序号对不上所以从
            # 第一页老实翻；前面那个分类这轮没轮到，不该有它的条目
            self.assertEqual(final[u"progress"][u"items_found"], 4)
            self.assertEqual(page_map(child.store, job_id),
                             {u"c01/101.html": [1, 1, 2, 2]})

    def test_resumed_category_keeps_page_cap(self):
        """页数闸门按「这一类一共翻过几页」算：续跑不能把额度重新放开。"""
        build_site(self.site, [(u"c00", u"甲类")], pages=3, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/"),
                                      u"scope": u"category",
                                      u"categories": [u"c00/100.html"],
                                      u"max_pages": 2})
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            progress = job.progress
            progress[u"categories"] = [
                {u"page_key": u"c00/100.html", u"name": u"甲类",
                 u"url": self.site.url(u"/c00/100.html")}]
            progress[u"cursor"] = {u"category_index": 0, u"page_no": 2,
                                   u"url": self.site.url(u"/c00/100-2.html")}
            harness.service._persist(job, force=True)

            child = harness.spawn()
            self.harnesses.append(child)
            child.start()
            final = child.wait_final(job_id)
            # 断点前已翻 2 页 = 闸门用完：断点页采完就停，不会翻到第 3 页
            # （这个夹具里第 1 页本来就没采过，所以库里只有断点页那 2 条）
            self.assertEqual(final[u"progress"][u"stopped_by"], u"max_pages")
            self.assertEqual(sorted(page_map(child.store, job_id)[
                u"c00/100.html"]), [2, 2])


class TestCrawlShutdownInterrupt(CrawlCase):
    """停机 = 中断（回队列等重启），取消 = 终态。"""

    def _slow_job(self, harness, items=2):
        created = harness.create({u"url": self.site.url(u"/")})
        job_id = created[u"job"][u"job_id"]
        harness.start()
        harness.wait_items(job_id, items)
        return job_id

    def test_shutdown_requeues_running_job(self):
        build_site(self.site, CATEGORIES, pages=3, per_page=3)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.2,
                                             u"crawl_page_delay_max": 0.2})
            job_id = self._slow_job(harness)
            harness.service.shutdown(timeout=5)
            record = harness.store.load_crawl_job(job_id)
            self.assertEqual(record[u"status"], u"queued",
                             u"停机不该把采集任务取消")
            self.assertIn(u"重启", record[u"message"])
            self.assertEqual(record[u"progress"][u"stopped_by"], u"interrupted")
            self.assertEqual(record[u"progress"][u"stopped_label"],
                             u"服务停止，等待重启继续")
            kept = harness.store.count_crawl_items(job_id)
            self.assertGreater(kept, 0)

            # 换个实例（模拟服务重启）：自动重新排队并跑完
            child = harness.spawn()
            self.harnesses.append(child)
            requeued = child.job(job_id)
            self.assertEqual(requeued[u"status"], u"queued")
            self.assertEqual(child.store.count_crawl_items(job_id), kept)
            child.start()
            running = child.job(job_id)
            deadline = time.time() + 10
            while running[u"status"] != u"running" and time.time() < deadline:
                time.sleep(0.05)
                running = child.job(job_id)
            self.assertEqual(running[u"status"], u"running")
            # 重新开跑就把「停机打断」的标记清掉（界面不该还挂着等待重启）
            self.assertEqual(running[u"progress"].get(u"stopped_by") or u"", u"")
            final = child.wait_final(job_id)
            self.assertEqual(final[u"status"], u"done")
            self.assertEqual(final[u"progress"][u"stopped_by"], u"finished")
            self.assertEqual(final[u"progress"][u"items_found"],
                             child.store.count_crawl_items(job_id))

    def test_explicit_cancel_is_still_final(self):
        build_site(self.site, CATEGORIES, pages=3, per_page=3)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.2,
                                             u"crawl_page_delay_max": 0.2})
            job_id = self._slow_job(harness)
            harness.service.cancel(u"admin", job_id)
            final = harness.wait_final(job_id)
            self.assertEqual(final[u"status"], u"cancelled")
            self.assertEqual(final[u"progress"][u"stopped_by"], u"cancelled")
            self.assertEqual(harness.store.load_crawl_job(job_id)[u"status"],
                             u"cancelled")

    def test_interrupted_job_is_not_pruned(self):
        """中断的任务不算「已结束」，清理历史任务时不能把它连条目一起删。"""
        build_site(self.site, CATEGORIES, pages=3, per_page=3)
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.2,
                                             u"crawl_page_delay_max": 0.2,
                                             u"crawl_job_limit": 1})
            job_id = self._slow_job(harness)
            harness.service.shutdown(timeout=5)
            listed = dict((job[u"job_id"], job)
                          for job in harness.service.list(u"admin")[u"jobs"])
            self.assertIn(job_id, listed)
            self.assertEqual(listed[job_id][u"status"], u"queued")
            self.assertGreater(harness.store.count_crawl_items(job_id), 0)

    def test_queued_job_untouched_by_shutdown(self):
        build_site(self.site, CATEGORIES, pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            harness.service.shutdown(timeout=2)
            record = harness.store.load_crawl_job(job_id)
            self.assertEqual(record[u"status"], u"queued")
            self.assertEqual(record[u"progress"].get(u"stopped_by") or u"", u"")


if __name__ == u"__main__":     # pragma: no cover
    unittest.main()