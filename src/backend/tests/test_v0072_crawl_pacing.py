# -*- coding: utf-8 -*-
"""v0072：采集的节流与重试可以**按任务**填（下载页上能设，不用改 config.py）。

载荷新增 6 个可选字段：``page_delay_min`` / ``page_delay_max``（页与页之间，含分类
之间那一跳）、``item_delay_min`` / ``item_delay_max``（逐条取址时每条之间，
``resolve=false`` 不生效）、``retry`` / ``play_retry``（页面 / 播放页抓取尝试次数）。

这个模块盯的死线：
1. 载荷填的页间隔**真的被用上**（记下来的秒数落在 [min,max]，且明显低于默认 1.5–3）；
2. 逐条间隔只在 ``resolve=true`` 时生效；
3. ``min > max`` 自动对调；
4. 越界夹到硬边界（填 999 页间隔 → 实际 60 秒），不报 400；
5. 非数字 / 负数当缺省，沿用全局（settings 的 ``crawl_*`` → config 常量）；
6. ``retry`` 真的决定尝试次数（站点第 1 次回错误码：``retry=1`` 就失败、``retry=2`` 就成功）；
7. 跑一半重启续跑，用的还是**这个任务自己**的间隔，不退回全局默认；
8. ``list()`` 信封带 ``defaults``（界面预填），值等于当下生效值；
   ``detail()`` 回的是**这个任务真正会用的**那组值。

老载荷 / 老任务的语义一条没改：不带这 6 个字段时，走的还是原来那条链路。
"""
import time
import unittest

from dupcleaner import config
from dupcleaner.crawls import PACING_FIELDS

from tests.test_v0071_crawl_jobs import (CrawlCase, _Killed, build_site,
                                         fake_catalog)

# 界面预填用的那份 keys（多出来的四个是「可填范围」，前端拿它设 input 的 min/max）
DEFAULT_KEYS = set(PACING_FIELDS) | {u"delay_min_limit", u"delay_max_limit",
                                     u"retry_min", u"retry_max"}
PACING_SLOW = {u"crawl_page_delay_min": 1.5, u"crawl_page_delay_max": 3.0,
               u"crawl_item_delay_min": 0.9, u"crawl_item_delay_max": 2.0}


def watch_sleeps(service):
    """把 ``service._sleep`` 换成「只记不睡」的桩，返回记录下来的秒数列表。

    节流本来就是 ``random.uniform(min, max)`` 一个数，记下来就能直接判区间；
    不真睡，测试才不会因为改了间隔而变慢。
    """
    recorded = []

    def fake_sleep(job, seconds):
        recorded.append(float(seconds))

    service._sleep = fake_sleep
    return recorded


def in_range(values, low, high):
    return [v for v in values if not (low <= v <= high)]


class TestCrawlPacingPayload(CrawlCase):
    """载荷那 6 个字段的生效与夹边界。"""

    def test_page_delay_from_payload_is_used(self):
        """填了页间隔就用它；没填还是走全局（同一个站点、同一个测试台对跑）。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"中文字幕")],
                   pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness(settings=dict(PACING_SLOW))
            sleeps = watch_sleeps(harness.service)

            first_id, first = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"resolve": False,
                u"page_delay_min": 0.7, u"page_delay_max": 0.9})
            self.assertEqual(first[u"status"], u"done")
            mine = list(sleeps)
            self.assertTrue(mine, u"没记到任何等待")
            # resolve=false：一页只发一个请求，不会有逐条等待 → 记下来的全是页间隔
            self.assertEqual(in_range(mine, 0.7, 0.9), [],
                             u"页间隔没落在载荷填的 0.7–0.9 秒里: %r" % mine)
            self.assertLess(max(mine), 1.5, u"还是用了全局的 1.5–3 秒")
            # 2 类 × 每类 3 页（含一页空页）= 每类 2 次页间等待，再加分类之间那一跳
            self.assertGreaterEqual(len(mine), 4, u"等待次数太少，不像翻了这么多页: %r" % mine)

            second_id, second = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"resolve": False})
            self.assertEqual(second[u"status"], u"done")
            inherited = sleeps[len(mine):]
            self.assertTrue(inherited)
            self.assertEqual(in_range(inherited, 1.5, 3.0), [],
                             u"没填的任务该沿用全局 1.5–3 秒: %r" % inherited)

    def test_item_delay_only_applies_when_resolving(self):
        """逐条间隔只在逐条取址（``resolve=true``）时生效；列表模式不空等。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            sleeps = watch_sleeps(harness.service)
            job_id, job = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"resolve": True,
                u"page_delay_min": 0, u"page_delay_max": 0,
                u"item_delay_min": 0.3, u"item_delay_max": 0.4})
            self.assertEqual(job[u"status"], u"done")
            item_sleeps = [v for v in sleeps if v > 0]
            self.assertTrue(item_sleeps, u"resolve=true 时逐条间隔没生效")
            self.assertEqual(in_range(item_sleeps, 0.3, 0.4), [],
                             u"逐条等待不在载荷填的 0.3–0.4 秒: %r" % item_sleeps)

            sleeps[:] = []
            _id, plain = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"resolve": False,
                u"page_delay_min": 0, u"page_delay_max": 0,
                u"item_delay_min": 0.3, u"item_delay_max": 0.4})
            self.assertEqual(plain[u"status"], u"done")
            self.assertEqual([v for v in sleeps if v > 0], [],
                             u"resolve=false 还逐条空等: %r" % sleeps)

    def test_min_max_swapped(self):
        """min > max 自动对调（存下来的就是对调后的样子）。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({
                u"url": self.site.url(u"/"), u"resolve": False,
                u"page_delay_min": 0.9, u"page_delay_max": 0.3,
                u"item_delay_min": 0.6, u"item_delay_max": 0.2})
            job = created[u"job"]
            self.assertEqual((job[u"page_delay_min"], job[u"page_delay_max"]),
                             (0.3, 0.9))
            self.assertEqual((job[u"item_delay_min"], job[u"item_delay_max"]),
                             (0.2, 0.6))
            waits = watch_sleeps(harness.service)
            harness.start()
            final = harness.wait_final(job[u"job_id"])
            self.assertEqual(final[u"status"], u"done")
            self.assertEqual(in_range(waits, 0.3, 0.9), [],
                             u"对调后还是没按 0.3–0.9 跑: %r" % waits)

    def test_out_of_range_is_clamped_not_rejected(self):
        """填 999 页间隔 → 夹到 60 秒；界面填错不该把任务挡在门外（不报 400）。"""
        with fake_catalog():
            harness = self.harness()
            created = harness.create({
                u"url": self.site.url(u"/"), u"page_delay_min": 999,
                u"page_delay_max": 999, u"item_delay_min": -1,
                u"retry": 99, u"play_retry": 0})
            job = created[u"job"]
            job_id = job[u"job_id"]
            self.assertEqual((job[u"page_delay_min"], job[u"page_delay_max"]),
                             (float(config.CRAWL_DELAY_MAX_SEC_CEIL),
                              float(config.CRAWL_DELAY_MAX_SEC_CEIL)))
            self.assertIsNone(job[u"item_delay_min"])   # 负数 = 没填，照旧走全局
            self.assertEqual(job[u"retry"], config.CRAWL_ATTEMPTS_MAX)
            self.assertEqual(job[u"play_retry"], config.CRAWL_ATTEMPTS_MIN)
            # 生效值也确实是夹过的那组（不是只存下来没用）
            service = harness.service
            settings = service._settings_snapshot()
            self.assertEqual(service._pacing(settings,
                                             service._get(job_id))[u"page"],
                             (60.0, 60.0))
            self.assertEqual(service._attempts(settings, service._get(job_id)),
                             (5, 1))
            # 排队中就能取消：证明它是个正常任务，没被参数卡死
            self.assertEqual(service.cancel(u"admin", job_id)[u"job"][u"status"],
                             u"cancelled")

    def test_garbage_values_fall_back_to_global(self):
        """非数字 / 空串 / 缺省 → 当没填，沿用全局链路（老载荷行为一字不变）。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness(settings=dict(PACING_SLOW))
            created = harness.create({
                u"url": self.site.url(u"/"), u"resolve": False,
                u"page_delay_min": u"abc", u"page_delay_max": u"",
                u"item_delay_min": None, u"retry": u"x", u"play_retry": -2})
            job = created[u"job"]
            for key in PACING_FIELDS:
                self.assertIsNone(job[key], u"%s 应该是没填" % key)
            waits = watch_sleeps(harness.service)
            harness.start()
            final = harness.wait_final(job[u"job_id"])
            self.assertEqual(final[u"status"], u"done")
            self.assertTrue(waits)
            self.assertEqual(in_range(waits, 1.5, 3.0), [],
                             u"没填就该沿用全局 1.5–3 秒: %r" % waits)
            # detail 回的是「这个任务真正会用的值」= 当下生效的全局值
            seen = harness.job(job[u"job_id"])
            defaults = harness.service.defaults()
            for key in PACING_FIELDS:
                self.assertEqual(seen[key], defaults[key])

    def test_page_retry_count_comes_from_payload(self):
        """``retry`` 决定抓取尝试次数：站点第 1 次回 404，retry=1 就失败、retry=2 就成功。"""
        expect = build_site(self.site, [(u"c00", u"国产传媒")], pages=1,
                            per_page=2)
        with fake_catalog():
            harness = self.harness()
            watch_sleeps(harness.service)      # 退避别真睡（默认 1.5 秒一次）

            def flaky_shell(calls):
                """入口壳从登记表里摘掉，第 1 次要 404，之后照常回正文。"""
                original = self.site.httpd.dynamic

                def handler(path):
                    if path != u"/":
                        return original(path)
                    calls.append(path)
                    return None if len(calls) == 1 else shell
                self.site.httpd.dynamic = handler

            shell = self.site.httpd.pages.pop(u"/")
            first_calls = []
            flaky_shell(first_calls)
            first_id, first = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"retry": 1})
            self.assertEqual(first[u"status"], u"failed")
            self.assertTrue(first[u"error_code"], u"失败要带错误码")
            self.assertEqual(len(first_calls), 1,
                             u"retry=1 不该再试第二次: %r" % first_calls)

            second_calls = []
            flaky_shell(second_calls)
            second_id, second = self.run_to_end(harness, {
                u"url": self.site.url(u"/"), u"retry": 2})
            self.assertEqual(second[u"status"], u"done",
                             u"%s %s" % (second[u"error_code"],
                                         second[u"error_message"]))
            self.assertEqual(len(second_calls), 2,
                             u"retry=2 应该正好靠第二次补救: %r" % second_calls)
            self.assertEqual(second[u"progress"][u"items_found"],
                             expect[u"total"])


class TestCrawlPacingDefaults(CrawlCase):
    """随任务走 + 界面预填。"""

    def test_restart_keeps_job_pacing(self):
        """跑一半重启续跑：还是按这个任务自己的间隔，不退回全局默认。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"中文字幕")],
                   pages=2, per_page=2)
        payload = {u"url": self.site.url(u"/"), u"page_delay_min": 0.35,
                   u"page_delay_max": 0.4, u"item_delay_min": 0.15,
                   u"item_delay_max": 0.2, u"retry": 2}
        with fake_catalog():
            harness = self.harness(settings=dict(PACING_SLOW))
            created = harness.create(payload)
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            harness.service._persist(job, force=True)

            original = harness.service._crawl_category
            reasons = []
            waits = watch_sleeps(harness.service)

            def crash_after_first_category(*args, **kwargs):
                reason = original(*args, **kwargs)
                reasons.append(reason)
                harness.service._persist(job, force=True)
                raise _Killed()

            harness.service._crawl_category = crash_after_first_category
            with self.assertRaises(_Killed):
                harness.service._execute(job)
            self.assertEqual(reasons, [u"empty_page"])
            self.assertEqual(in_range(waits, 0.15, 0.4), [],
                             u"崩之前就该按任务自己的间隔: %r" % waits)

            harness.store.close()
            # 换个实例（同一个库）：全局间隔故意设成 1.5–3 秒，看任务认谁的
            child = harness.spawn(settings=dict(PACING_SLOW))
            self.harnesses.append(child)
            self.assertEqual(child.job(job_id)[u"status"], u"queued")
            resumed_waits = watch_sleeps(child.service)
            child.start()
            final = child.wait_final(job_id)
            self.assertEqual(final[u"status"], u"done")
            self.assertTrue(resumed_waits, u"续跑没发过请求？")
            self.assertEqual(in_range(resumed_waits, 0.15, 0.4), [],
                             u"续跑退回全局了: %r" % resumed_waits)
            self.assertTrue([v for v in resumed_waits if 0.35 <= v <= 0.4],
                            u"页间隔没按任务的 0.35–0.4: %r" % resumed_waits)
            self.assertEqual(
                child.service.detail(u"admin", job_id)[u"job"][u"page_delay_min"],
                0.35, u"detail 里任务自己的值也该照实回")

    def test_list_envelope_carries_defaults(self):
        """``list()`` 信封 = ``{"jobs": [...], "defaults": {...}}``，值取当下生效值。"""
        harness = self.harness()
        payload = harness.service.list(u"admin")
        self.assertEqual(set(payload), set([u"jobs", u"defaults"]))
        self.assertIsInstance(payload[u"jobs"], list)
        defaults = payload[u"defaults"]
        self.assertEqual(set(defaults), DEFAULT_KEYS)
        # 边界就是 config 里那四个硬边界
        self.assertEqual(defaults[u"delay_min_limit"], 0)
        self.assertEqual(defaults[u"delay_max_limit"], 60)
        self.assertEqual(defaults[u"retry_min"], 1)
        self.assertEqual(defaults[u"retry_max"], 5)
        # 值 = 当下生效值（测试台把 crawl_* 都设成 0；没开 crawl_retry 就跟 download_retry 走）
        service = harness.service
        settings = service._settings_snapshot()
        delays = service._pacing(settings)
        page_attempts, play_attempts = service._attempts(settings)
        self.assertEqual(defaults[u"page_delay_min"], delays[u"page"][0])
        self.assertEqual(defaults[u"page_delay_max"], delays[u"page"][1])
        self.assertEqual(defaults[u"item_delay_min"], delays[u"item"][0])
        self.assertEqual(defaults[u"item_delay_max"], delays[u"item"][1])
        self.assertEqual(defaults[u"retry"], page_attempts)
        self.assertEqual(defaults[u"play_retry"], play_attempts)
        self.assertEqual(defaults, service.defaults())
        # 老前端只看 jobs：新增键不影响原来的顺序（新的在前）
        first = harness.create({u"url": self.site.url(u"/")})[u"job"][u"job_id"]
        time.sleep(0.01)          # created_epoch 决定顺序：隔开一点，别撞上同一刻
        second = harness.create({u"url": self.site.url(u"/")})[u"job"][u"job_id"]
        listed = harness.service.list(u"admin")
        self.assertEqual([j[u"job_id"] for j in listed[u"jobs"]],
                         [second, first])
        self.assertEqual(set(listed), set([u"jobs", u"defaults"]))

    def test_defaults_follow_settings_and_job_overrides(self):
        """settings 改了就跟着改；``detail()`` 回的是这个任务真正会用的那组。"""
        harness = self.harness(settings={
            u"crawl_page_delay_min": 2.5, u"crawl_page_delay_max": 4.0,
            u"crawl_item_delay_min": 1.0, u"crawl_item_delay_max": 1.5,
            u"crawl_retry": 4, u"crawl_play_retry": 2})
        defaults = harness.service.defaults()
        self.assertEqual(defaults[u"page_delay_min"], 2.5)
        self.assertEqual(defaults[u"page_delay_max"], 4.0)
        self.assertEqual(defaults[u"item_delay_min"], 1.0)
        self.assertEqual(defaults[u"item_delay_max"], 1.5)
        self.assertEqual(defaults[u"retry"], 4)
        self.assertEqual(defaults[u"play_retry"], 2)

        plain = harness.create({u"url": self.site.url(u"/")})[u"job"][u"job_id"]
        tuned = harness.create({
            u"url": self.site.url(u"/"), u"page_delay_min": 0.2,
            u"page_delay_max": 0.25, u"item_delay_min": 0.05,
            u"item_delay_max": 0.1, u"retry": 3,
            u"play_retry": 5})[u"job"][u"job_id"]
        # create 的回参：任务自己填了什么就是什么（没填的留 null）
        seen_tuned = harness.service.detail(u"admin", tuned)[u"job"]
        self.assertEqual(seen_tuned[u"page_delay_min"], 0.2)
        self.assertEqual(seen_tuned[u"retry"], 3)
        self.assertEqual(seen_tuned[u"play_retry"], 5)
        seen_plain = harness.service.detail(u"admin", plain)[u"job"]
        for key in PACING_FIELDS:
            self.assertEqual(seen_plain[key], defaults[key],
                             u"没填的任务，detail 要回当下生效值")
        # 落库往返一轮（模拟重启）之后，这套值还是这个任务的
        record = harness.store.load_crawl_job(tuned)
        self.assertEqual(record[u"pacing"][u"page_delay_min"], 0.2)
        self.assertEqual(record[u"pacing"][u"retry"], 3)


if __name__ == u"__main__":
    unittest.main()
