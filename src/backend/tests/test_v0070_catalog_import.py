# -*- coding: utf-8 -*-
"""v0070 列表页批量导入 + 组级串行（全程离线：本地假站点 + 假 FFmpeg）。

对应 docs/DOWNLOAD_CONTRACT.md §19：

- `catalog.extract_items / next_page_url / extract_category / resolve_media`
  这四个纯解析函数（结构照抄实测站点的苹果CMS 列表页：标题是十进制数字字符实体、
  封面在 `data-src`、锚点属性顺序不固定）；
- `DownloadService.parse_catalog` 的翻页与停止条件（`empty_page` /
  `duplicate_page` / `max_items` / `max_pages` / `fetch_failed`）、逐条解析播放
  地址（个别条目解析失败不算整体失败）；
- 创建任务时写入组级串行标记，以及调度闸门：**只有这一组**一次只跑一个任务，
  全局并发数不变（换成非串行组照样同时跑满 2 个）。

假站点用 `http.server` 在 127.0.0.1 起一个端口，不发真实网络请求；合并用假
FFmpeg（只看参数与产物），所以本机没装 ffmpeg 也能跑。
"""

from __future__ import absolute_import

import contextlib
import http.server
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from dupcleaner import catalog, config
from dupcleaner import downloads as downloads_module
from dupcleaner.downloads import DownloadService
from dupcleaner.errors import ApiError, path_not_allowed
from dupcleaner.store import Store


# ----------------------------------------------------------------------
# 假站点素材：结构照实测的苹果CMS 列表页
# ----------------------------------------------------------------------
def entities(text):
    """把文字转成十进制数字字符实体（实测站点就是这么输出标题的）。"""
    return u"".join(u"&#%d;" % ord(ch) for ch in text)


def list_page(category, items, pagination=u""):
    """拼一个列表页。`items`：[{"id","title","cover"} 或含 "no_caption"]。"""
    units = []
    for item in items:
        cover = item.get("cover") or u"/upload/%s.png" % item["id"]
        if item.get("no_caption"):
            # 没有标题 div：只能从 img 的 alt 取标题
            units.append(
                u'<a href="/detail/%s.html" target="_blank" '
                u'class="video-unit"><div class="video-unit__pic">'
                u'<img class="lazyload" src="/template/pondo/images/lazy.svg" '
                u'data-src="%s" alt="%s"></div></a>'
                % (item["id"], cover, item["title"]))
            continue
        # 属性顺序故意不统一：有的 class 在前、有的 href 在前
        if item.get("attrs_first"):
            units.append(
                u'<a class="video-unit video-unit--b" target="_blank" '
                u'href="/detail/%s.html"><div class="video-unit__pic">'
                u'<img class="lazyload" src="/lazy.svg" data-src="%s"></div>'
                u'<div class="video-unit__caption">%s</div></a>'
                % (item["id"], cover, entities(item["title"])))
            continue
        units.append(
            u'<a name="rdmonclick" href="/detail/%s.html" target="_blank" '
            u'class="video-unit"><div class="video-unit__pic objectfit">'
            u'<img class="lazyload thumb b-error" src="/lazy.svg" '
            u'data-src="%s"></div>'
            u'<div class="video-unit__caption">%s</div></a>'
            % (item["id"], cover, entities(item["title"])))
    return u"""<!DOCTYPE html>
<html><head><title>{category} - 示例站点</title></head>
<body>
<h1 class="page-title">{category}</h1>
<div class="list col-list">{units}
</div>
<div class="pagination">{pagination}</div>
</body></html>""".format(category=category, units=u"\n".join(units),
                          pagination=pagination)


def play_page(title, media_url, item_id):
    """播放页：`var player_aaaa={...}` 里带 m3u8 地址（斜杠是转义过的）。"""
    return u"""<!DOCTYPE html>
<html><head><title>正在播放_{title} - 示例站点</title></head>
<body>
<div class="player-box">
<iframe id="iframe" src="/player/play.html"></iframe>
<script type="text/javascript">var player_aaaa={{"flag":"play","encrypt":0,'
'"link":"\\/detail\\/{item_id}.html","player_name":"demo",'
'"url":"{media_url}","from":"demo","cod":1}};</script>
</div></body></html>""".format(title=title, item_id=item_id,
                                media_url=media_url.replace(u"/", u"\\/"))


def empty_play_page(item_id):
    """播放页存在但没有任何可用播放地址（实测站点偶发这样）。"""
    return (u'<!DOCTYPE html><html><head><title>暂无播放地址</title></head>'
            u'<body><div class="tip">资源还没有上传，请稍后再试</div>'
            u'</body></html>')


def page_items(start, count):
    return [{u"id": str(start + index),
             u"title": u"示例条目 %d 第%d集" % (start + index, index + 1)}
            for index in range(count)]


PAGINATION = (u'<a href="/list/7.html">1</a><a href="/list/7-2.html">2'
              u'</a><a href="/list/7-3.html">3</a>'
              u'<a href="/list/7-4.html">4</a><a href="/list/7-5.html">5'
              u'</a>')


# ----------------------------------------------------------------------
# 假站点：列表页 / 播放页 / m3u8 / 分片，可注入 500 与延迟
# ----------------------------------------------------------------------
class FakeSiteHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def _body_for(self, path):
        server = self.server
        if path in server.pages:
            return server.pages[path].encode("utf-8"), \
                "text/html; charset=utf-8"
        if path in server.texts:
            return server.texts[path].encode("utf-8"), \
                "application/vnd.apple.mpegurl"
        if path in server.blobs:
            return server.blobs[path], "application/octet-stream"
        return None, None

    def do_GET(self):
        server = self.server
        server.requests.append(self.path)
        path = self.path.split("?")[0]
        delay = float(server.delays.get(path, 0.0))
        if server.default_delay and path.startswith(u"/media/"):
            delay = max(delay, float(server.default_delay))
        if delay > 0:
            time.sleep(delay)
        if int(server.errors.get(path, 0)) > 0:
            self.send_response(int(server.errors[path]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body, content_type = self._body_for(path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class FakeSite(object):
    def __init__(self):
        self.httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), FakeSiteHandler)
        self.httpd.pages = {}
        self.httpd.texts = {}
        self.httpd.blobs = {}
        self.httpd.errors = {}
        self.httpd.delays = {}
        self.httpd.default_delay = 0.0
        self.httpd.requests = []
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02},
                                       daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self.thread.join(timeout=5)

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def page(self, path, html, status=0):
        self.httpd.pages[path] = html
        if status:
            self.httpd.errors[path] = status
        return self.url(path)

    def media(self, prefix, duration_per_seg=4.0, segments=3):
        """造一个可下载的 HLS：index.m3u8 + 3 个分片（分片路径都登记延迟）。"""
        lines = [u"#EXTM3U", u"#EXT-X-VERSION:3", u"#EXT-X-TARGETDURATION:4",
                 u"#EXT-X-MEDIA-SEQUENCE:0"]
        each = float(duration_per_seg)     # 3 片 ×4s = 12s；假 FFmpeg 报 10s，
                                           # 在 5s 容差内，校验照样通过
        for index in range(segments):
            lines.append(u"#EXTINF:%.3f," % each)
            lines.append(u"seg%d.ts" % index)
            self.httpd.blobs["%s/seg%d.ts" % (prefix, index)] = \
                b"SEG" + bytes(bytearray([index])) * 600
            self.httpd.delays["%s/seg%d.ts" % (prefix, index)] = 0.2
        lines.append(u"#EXT-X-ENDLIST")
        self.httpd.texts["%s/index.m3u8" % prefix] = u"\n".join(lines) + u"\n"
        return self.url("%s/index.m3u8" % prefix)


# ----------------------------------------------------------------------
# 假 FFmpeg / 假共享目录（照 test_v0051_downloads 的做法）
# ----------------------------------------------------------------------
class FakeMergeTool(object):
    def __init__(self):
        self.calls = []
        self.probe_duration = 10.0

    def available(self):
        return True

    def run(self, args, timeout=180.0, stop_check=None):
        self.calls.append(list(args))
        out = args[-1]
        with open(out, "wb") as handle:
            handle.write(b"FAKEMP4" + b"0" * 1024)
        return 0, b"", b""

    def probe_media(self, path, timeout, stop_check=None):
        return {"duration": self.probe_duration, "has_audio": True,
                "has_subtitle": False, "audio_streams": [],
                "subtitle_streams": [], "video_streams": []}


class ShareStub(object):
    def __init__(self, root):
        self.root = os.path.abspath(root)

    def share_root(self, path):
        base = os.path.abspath(path)
        if base != self.root and not base.startswith(self.root + os.sep):
            raise path_not_allowed(u"不在共享目录内: %s" % path)
        return {"path": self.root}


class Harness(object):
    """下载服务 + 假站点 + 假 FFmpeg；串行测试要真跑任务，所以起完整的调度器。

    `autostart=False`：只建服务与写库，不起调度线程（用来模拟「进程重启前
    排好队、重启后才开始跑」）。
    """

    def __init__(self, concurrency=2, autostart=True):
        self.tmpdir = tempfile.mkdtemp(prefix="dc-dl70-")
        self.share = os.path.join(self.tmpdir, "share")
        self.downloads = os.path.join(self.share, "downloads")
        os.makedirs(self.downloads, exist_ok=True)
        web = os.path.join(self.tmpdir, "web")
        os.makedirs(web, exist_ok=True)
        with open(os.path.join(web, "index.html"), "w", encoding="utf-8") as f:
            f.write(u"x")
        self.config = config.RuntimeConfig(
            data_dir=os.path.join(self.tmpdir, "data"),
            web_dir=web,
            dev_mode=True,
            dev_roots=[self.share],
            dev_password="devpass",
            environ={},
        )
        self.store = Store(self.config.data_dir)
        self.tool = FakeMergeTool()
        self.settings = {
            "download_enabled": True,
            "download_output_dir": self.downloads,
            "download_concurrency": concurrency,
            "download_segment_concurrency": 1,
            "download_retry": 1,
            "download_timeout_sec": 10,
            "download_rate_limit_kbps": 0,
            "download_max_height": 0,
            "download_user_agent": "test-agent",
            "download_referer": "",
            "download_cookie": "",
            "download_proxy": "",
            "download_allow_private": True,
            "download_keep_temp": False,
            "download_min_free_gb": 0,
            "download_verify_tolerance_sec": 5,
            "download_job_limit": 20,
            "download_subdir_mode": "none",
            "download_subdir_template": "{site}/{date}",
            "download_auto_scan": False,
            "download_auto_subtitle": False,
            "download_skip_existing": True,
            "download_auto_retry": False,
            "download_auto_retry_max": 2,
            "download_offpeak_enabled": False,
            "download_offpeak_start": "01:00",
            "download_offpeak_end": "08:00",
            "download_offpeak_rate_limit_kbps": 0,
            "download_name_template": "{title}",
        }
        # Linux 上 /tmp 在 config.POSIX_BLOCKED_PREFIXES 里，下载输出目录会被判
        # 「禁止访问系统目录」（开发机是 Windows 时不会命中）。测试只需要一个能写
        # 的临时目录：这里只放开 check_path_safety 这一步，下载/合并/调度照旧跑。
        self._path_patch = mock.patch(
            "dupcleaner.downloads.check_path_safety",
            lambda path, **_kw: os.path.normpath(str(path)))
        self._path_patch.start()
        self.service = DownloadService(
            self.config, self.store, ShareStub(self.share),
            lambda: dict(self.settings), ffmpeg_tool=self.tool)
        if autostart:
            self.service.start()

    def cleanup(self):
        try:
            self.service.shutdown(timeout=3)
        finally:
            self._path_patch.stop()
            try:
                self.store.close()
            except Exception:
                pass
            shutil.rmtree(self.tmpdir, ignore_errors=True)


@contextlib.contextmanager
def fast_sleeps(cap=0.01):
    """缩短 v0070 的翻页 / 逐条解析退避（`dupcleaner.downloads` 用的是
    `import time`，所以 patch `time.sleep` 就是全局生效）。

    调度器用的是 `threading.Event.wait`，不受影响；假站点的分片延迟只在
    串行测试里用，那边不打这个补丁。
    """
    real = time.sleep

    def _sleep(seconds):
        try:
            real(min(float(seconds), cap))
        except Exception:
            real(cap)

    with mock.patch("time.sleep", _sleep):
        yield


def paging_site(site, items_per_page=(10, 8), empty_tail=True):
    """3 页假列表：第 1/2 页有条目，第 3 页 0 条目（实测不存在的页也回 200）。"""
    ids = []
    start = 1001
    for index, count in enumerate(items_per_page):
        items = page_items(start - index * 20, count)
        ids.extend(item["id"] for item in items)
        path = u"/list/7.html" if index == 0 else \
            u"/list/7-%d.html" % (index + 1)
        site.page(path, list_page(u"示例分类", items, PAGINATION))
    if empty_tail:
        site.page(u"/list/7-3.html",
                  list_page(u"示例分类", [], PAGINATION))
    return ids


# ----------------------------------------------------------------------
# 纯解析：条目 / 下一页 / 分类 / 播放地址
# ----------------------------------------------------------------------
class CatalogParseTest(unittest.TestCase):
    def setUp(self):
        self.page_url = u"http://127.0.0.1:1/list/7.html"
        self.html = list_page(
            u"示例分类",
            [{u"id": u"1002", u"title": u"示例条目标题 DEMO-001"},
             {u"id": u"1001", u"title": u"【巨av 网】DEMO-001",
              u"attrs_first": True},
             {u"id": u"1000", u"title": u"从 alt 取标题",
              u"no_caption": True, u"cover": u"http://cdn.t/1000.png"},
             {u"id": u"1002", u"title": u"重复条目应被去重"}],
            PAGINATION)

    def test_extract_items_real_structure(self):
        items = catalog.extract_items(self.html, self.page_url)
        self.assertEqual([item["item_id"] for item in items],
                         [u"1002", u"1001", u"1000"])
        # 数字字符实体解码 + 去站点噪声，且保持文档顺序
        self.assertEqual(items[0]["title"], u"示例条目标题 DEMO-001")
        self.assertEqual(items[1]["title"], u"【巨av 网】DEMO-001")
        self.assertEqual(items[2]["title"], u"从 alt 取标题")
        for item in items[:2]:
            self.assertEqual(
                item["detail_url"],
                u"http://127.0.0.1:1/detail/%s.html" % item["item_id"])
            self.assertEqual(
                item["play_url"],
                u"http://127.0.0.1:1/play/%s-1-1.html" % item["item_id"])
        # 封面取 data-src 并补成绝对地址；缺省封面是相对地址也要补
        self.assertEqual(items[2]["cover_url"], u"http://cdn.t/1000.png")
        self.assertEqual(items[0]["cover_url"],
                         u"http://127.0.0.1:1/upload/1002.png")
        self.assertEqual(sorted(items[0].keys()),
                         [u"cover_url", u"detail_url", u"item_id",
                          u"play_url", u"title"])

    def test_extract_items_tolerates_junk(self):
        self.assertEqual(catalog.extract_items(u"", self.page_url), [])
        self.assertEqual(catalog.extract_items(None, self.page_url), [])
        self.assertEqual(
            catalog.extract_items(u'<a href="/other/1.html">x</a>',
                                  self.page_url), [])

    def test_next_page_url(self):
        self.assertEqual(
            catalog.next_page_url(u"http://x.test/list/7.html"),
            u"http://x.test/list/7-2.html")
        self.assertEqual(
            catalog.next_page_url(u"http://x.test/list/7-2.html"),
            u"http://x.test/list/7-3.html")
        self.assertEqual(
            catalog.next_page_url(u"http://x.test/list/7-9.html"),
            u"http://x.test/list/7-10.html")
        # 查询串保留（有些站靠它分页），页号照 .html 文件名往后推
        self.assertEqual(
            catalog.next_page_url(u"http://x.test/list/7.html?m=videolist"),
            u"http://x.test/list/7-2.html?m=videolist")
        # 文件名不带页号时补 -2（实测 71.html 的下一页就是 71-2.html）
        self.assertEqual(
            catalog.next_page_url(u"http://x.test/list.html"),
            u"http://x.test/list-2.html")
        # 判不出下一页就返回 None，绝不瞎猜
        for url in (u"", None, u"http://x.test/list/7",
                    u"ftp://x.test/71.html", u"/list/7.html"):
            self.assertFalse(catalog.next_page_url(url), url)

    def test_extract_category(self):
        self.assertEqual(catalog.extract_category(self.html, self.page_url),
                         u"示例分类")
        # 真站形态：没有 h1、没有面包屑，只有 SEO 长标题 + 分页条
        # （实测第一版把整串关键词当成了分类名，必须剥成「人妻」）
        self.assertEqual(
            catalog.extract_category(
                u"<html><head><title>最新好看的人妻-最新人妻-经典人妻推荐-"
                u"第2页 - 一本道视频_不用下载就能看的视频网站</title></head>"
                u'<body><a href="/list/8-2.html">2</a>'
                u'<a href="/list/8.html">1</a></body></html>',
                u"http://x.test/list/8.html"),
            u"人妻")
        # 导航里指向本页的链接优先于标题（带分页后缀的分页条不算）
        self.assertEqual(
            catalog.extract_category(
                u"<html><head><title>最新好看的丝袜-第1页 - 站名</title></head>"
                u'<body><a href="/list/9-2.html">2</a>'
                u'<a href="/list/9.html">1</a>'
                u'<a href="/list/9.html">丝袜</a></body></html>',
                u"http://x.test/list/9-2.html"),
            u"丝袜")
        self.assertEqual(
            catalog.extract_category(
                u"<html><head><title>示例分类 中文字幕_示例影视</title></head>"
                u"<body></body></html>", self.page_url),
            u"示例分类 中文字幕")
        self.assertEqual(
            catalog.extract_category(
                u'<html><body><div class="breadcrumb"><a href="/">首页</a>'
                u'<a href="/list/7.html">示例分类</a></div></body></html>',
                self.page_url),
            u"示例分类")
        self.assertEqual(catalog.extract_category(u"<html></html>",
                                                  self.page_url), u"")

    def test_resolve_media(self):
        html = play_page(u"DEMO-001",
                         u"https://m3u8.t/20260920/acd5/index.m3u8",
                         u"1002")
        media = catalog.resolve_media(html, u"http://x/play/1002-1-1.html")
        self.assertEqual(media["media_url"],
                         u"https://m3u8.t/20260920/acd5/index.m3u8")
        self.assertEqual(media["kind"], u"hls")
        # 播放页存在但没有媒体地址：media_url/kind 空，标题照样带回来
        media = catalog.resolve_media(empty_play_page(u"1000"),
                                      u"http://x/p.html")
        self.assertEqual(media["media_url"], u"")
        self.assertEqual(media["kind"], u"")
        self.assertEqual(media["title"], u"暂无播放地址")
        self.assertEqual(catalog.resolve_media(u"", u"http://x/p.html"),
                         {u"media_url": u"", u"kind": u"", u"title": u""})


# ----------------------------------------------------------------------
# parse_catalog：翻页停止条件 + 逐条解析
# ----------------------------------------------------------------------
class CatalogImportTest(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite().start()
        self.h = Harness()

    def tearDown(self):
        self.h.cleanup()
        self.site.stop()

    def _service(self):
        return self.h.service

    def test_three_pages_stop_at_empty_page(self):
        paging_site(self.site)
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/7.html"),
                          u"max_pages": 5, u"max_items": 20,
                          u"resolve": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["category"], u"示例分类")
        # 第 3 页 0 条目：这就是到底了（导航只标到 5 页，不能信）
        self.assertEqual(result["pages_scanned"], 3)
        self.assertEqual(result["stopped_by"], u"empty_page")
        self.assertFalse(result["has_more"])
        self.assertEqual(len(result["items"]), 18)
        self.assertTrue(result["page_url"].endswith(u"/list/7-3.html"))
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["unresolved"], 0)

    def test_max_items_truncates(self):
        paging_site(self.site)
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/7.html"),
                          u"max_pages": 9, u"max_items": 15,
                          u"resolve": False})
        self.assertEqual(len(result["items"]), 15)
        self.assertEqual(result["stopped_by"], u"max_items")
        self.assertTrue(result["has_more"])
        self.assertEqual(result["pages_scanned"], 2)
        # 顺序稳定：第 15 条是第 2 页的第 5 条
        ids = [item["item_id"] for item in result["items"]]
        self.assertEqual(len(set(ids)), 15)

    def test_max_pages_stop(self):
        paging_site(self.site)
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/7.html"),
                          u"max_pages": 2, u"max_items": 200,
                          u"resolve": False})
        self.assertEqual(result["pages_scanned"], 2)
        self.assertEqual(result["stopped_by"], u"max_pages")
        self.assertTrue(result["has_more"])
        self.assertEqual(len(result["items"]), 18)

    def test_no_next_page_stop(self):
        """`list.php?m=videolist&t=71` 这类地址推不出下一页：取完一页就收。"""
        self.site.page(u"/list/list.php",
                       list_page(u"示例分类", page_items(1001, 5), u""))
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/list.php"
                                                u"?m=videolist&t=71"),
                          u"max_pages": 9, u"max_items": 200,
                          u"resolve": False})
        self.assertEqual(result["pages_scanned"], 1)
        self.assertEqual(result["stopped_by"], u"no_next_page")
        self.assertFalse(result["has_more"])
        self.assertEqual(len(result["items"]), 5)

    def test_duplicate_page_stops(self):
        items = page_items(1001, 6)
        html = list_page(u"示例分类", items, PAGINATION)
        self.site.page(u"/list/88.html", html)
        self.site.page(u"/list/88-2.html", html)   # 第 2 页与第 1 页一模一样
        self.site.page(u"/list/88-3.html", html)
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/88.html"),
                          u"max_pages": 9, u"max_items": 200,
                          u"resolve": False})
        # 地址推得下去、但本页没有新条目：也停，别死循环
        self.assertEqual(result["stopped_by"], u"duplicate_page")
        self.assertEqual(result["pages_scanned"], 2)
        self.assertEqual(len(result["items"]), 6)
        self.assertFalse(result["has_more"])

    def test_first_page_failure_raises(self):
        self.site.page(u"/list/99.html", u"<html></html>", status=500)
        with fast_sleeps():
            with self.assertRaises(ApiError) as ctx:
                self._service().parse_catalog(
                    "admin", {u"url": self.site.url(u"/list/99.html")})
        self.assertEqual(ctx.exception.code, "HTTP_STATUS")
        self.assertEqual(
            len([p for p in self.site.httpd.requests
                 if p.startswith(u"/list/99.html")]), 3)   # 重试 3 次

    def test_later_page_failure_keeps_results(self):
        paging_site(self.site)
        self.site.httpd.errors[u"/list/7-2.html"] = 500
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/7.html"),
                          u"max_pages": 5, u"max_items": 200,
                          u"resolve": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["stopped_by"], u"fetch_failed")
        self.assertEqual(result["pages_scanned"], 1)
        self.assertEqual(len(result["items"]), 10)
        self.assertFalse(result["has_more"])

    def test_bad_arguments(self):
        paging_site(self.site)
        url = self.site.url(u"/list/7.html")
        for payload in ({u"url": url, u"max_pages": 0},
                        {u"url": url, u"max_pages": 51},
                        {u"url": url, u"max_items": 0},
                        {u"url": url, u"max_items": 99999},
                        {u"url": u""}):
            with self.assertRaises(ApiError) as ctx:
                self._service().parse_catalog("admin", payload)
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT", payload)

    def test_resolve_play_pages(self):
        items = page_items(1001, 4)
        self.site.page(u"/list/77.html",
                       list_page(u"示例分类", items, PAGINATION))
        broken = items[-1]["id"]
        for index, item in enumerate(items):
            if item["id"] == broken:
                self.site.page(u"/play/%s-1-1.html" % item["id"],
                               empty_play_page(item["id"]))
                continue
            self.site.page(
                u"/play/%s-1-1.html" % item["id"],
                play_page(item["title"],
                          u"http://127.0.0.1:%d/media/%s/index.m3u8"
                          % (self.site.port, item["id"]),
                          item["id"]))
        with fast_sleeps():
            result = self._service().parse_catalog(
                "admin", {u"url": self.site.url(u"/list/77.html"),
                          u"max_pages": 1, u"max_items": 4, u"resolve": True})
        self.assertTrue(result["ok"])
        # 只允许翻 1 页：页数用完就停，has_more 让前端提示「还有，继续导」
        self.assertEqual(result["stopped_by"], u"max_pages")
        self.assertTrue(result["has_more"])
        self.assertEqual(result["resolved"], 3)
        self.assertEqual(result["unresolved"], 1)
        self.assertEqual(len(result["items"]), 4)
        for item in result["items"]:
            self.assertEqual(
                sorted(item.keys()),
                [u"cover_url", u"detail_url", u"error", u"item_id",
                 u"kind", u"media_url", u"play_url", u"title"])
            if item["item_id"] == broken:
                # 单条解析失败：只给它 media_url="" + error，不整体失败
                self.assertEqual(item["media_url"], u"")
                self.assertTrue(item["error"])
            else:
                self.assertEqual(
                    item["media_url"],
                    u"http://127.0.0.1:%d/media/%s/index.m3u8"
                    % (self.site.port, item["item_id"]))
                self.assertEqual(item["kind"], u"hls")
                self.assertFalse(item["error"])


# ----------------------------------------------------------------------
# 组级串行：只锁本组，全局并发数不变
# ----------------------------------------------------------------------
class GroupSerialTest(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite().start()
        self.h = Harness(concurrency=2)

    def tearDown(self):
        self.h.cleanup()
        self.site.stop()

    def _wait_all(self, job_ids, timeout=25.0, service=None):
        service = service or self.h.service
        deadline = time.time() + timeout
        while time.time() < deadline:
            jobs = [service.get(job_id) for job_id in job_ids]
            if all(job.status in downloads_module.FINAL_STATUSES
                   for job in jobs):
                return jobs
            time.sleep(0.02)
        raise AssertionError(u"任务未在 %.1fs 内结束" % timeout)

    def _queue_rows(self):
        """队列快照里的全部任务行，按 job_id 索引。"""
        snapshot = self.h.service.queue_snapshot()
        return {item["job_id"]: item
                for key in ("active", "queued", "paused", "recent")
                for item in snapshot.get(key) or []}

    def _peak_running(self, job_ids, timeout=25.0, service=None):
        """轮询观测同时处于 running 的任务数峰值。"""
        service = service or self.h.service
        peak = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            counts = service.counts()
            peak = max(peak, int(counts.get("running") or 0))
            if all(service.get(job_id).status
                   in downloads_module.FINAL_STATUSES for job_id in job_ids):
                return peak
            time.sleep(0.02)
        raise AssertionError(u"任务未在 %.1fs 内结束" % timeout)

    def test_serial_group_runs_one_at_a_time(self):
        first = self.site.media(u"/media/a")
        second = self.site.media(u"/media/b")
        created = self.h.service.create(
            "admin", {u"urls": [first, second],
                      u"group_title": u"列表页导入", u"serial": True})
        group = created["group"]
        self.assertTrue(group["serial"])
        job_ids = [job["job_id"] for job in created["jobs"]]
        self.assertEqual(len(job_ids), 2)
        # 队列快照也要带组串行标记（前端任务行的「串行」徽标靠它）
        rows = self._queue_rows()
        for job_id in job_ids:
            self.assertTrue(rows[job_id]["group"]["serial"], job_id)
            self.assertEqual(rows[job_id]["group"]["group_id"],
                             group["group_id"])
        peak = self._peak_running(job_ids)
        # 串行组：即使全局并发数是 2，同时也只能跑 1 个
        self.assertEqual(peak, 1)
        jobs = self._wait_all(job_ids)
        for job in jobs:
            self.assertEqual(job.status, u"done", job.error_message)
        # 组记录里字段一直在（重启后也一样）
        stored = self.h.store.load_download_group(group["group_id"])
        self.assertTrue(stored["serial"])
        self.assertTrue(self.h.service.get_group(group["group_id"])[u"serial"])

    def test_plain_group_runs_two_at_a_time(self):
        first = self.site.media(u"/media/c")
        second = self.site.media(u"/media/d")
        created = self.h.service.create(
            "admin", {u"urls": [first, second],
                      u"options": {u"group_serial": False}})
        self.assertFalse(created["group"][u"serial"])
        job_ids = [job["job_id"] for job in created["jobs"]]
        for job_id in job_ids:
            # 对照组：不带串行标记的组，队列行里 serial 必须是 False
            self.assertFalse(self._queue_rows()[job_id]["group"]["serial"],
                             job_id)
        peak = self._peak_running(job_ids)
        # 不带串行标记：同一组也能跑满全局并发数 2
        self.assertEqual(peak, 2)
        jobs = self._wait_all(job_ids)
        for job in jobs:
            self.assertEqual(job.status, u"done", job.error_message)

    def test_set_group_serial_toggle(self):
        url = self.site.media(u"/media/e")
        created = self.h.service.create("admin", {u"urls": [url]})
        group_id = created["group"]["group_id"]
        self.assertFalse(self.h.service.get_group(group_id)[u"serial"])
        view = self.h.service.set_group_serial(group_id, True)
        self.assertTrue(view[u"serial"])
        self.assertTrue(
            self.h.store.load_download_group(group_id)["serial"])
        # 调度缓存也要跟上，否则队列要等下一次回读才生效
        self.assertTrue(self.h.service._group_flags[group_id])
        view = self.h.service.set_group_serial(group_id, False)
        self.assertFalse(view[u"serial"])
        self.assertFalse(self.h.service._group_flags[group_id])
        with self.assertRaises(ApiError) as ctx:
            self.h.service.set_group_serial(u"dl-nope-nope", True)
        self.assertEqual(ctx.exception.code, u"NOT_FOUND")

    def test_serial_flag_survives_restart(self):
        """重启后队列里的老组照样串行：内存缓存空了，要回读组记录。

        先在**不起调度线程**的服务上排队（等价于「上次进程留下的队列」），
        再用一个新的服务对象加载并开跑 —— 新对象的 `_group_flags` 是空的。
        """
        first = self.site.media(u"/media/f")
        second = self.site.media(u"/media/g")
        idle = Harness(concurrency=2, autostart=False)
        try:
            created = idle.service.create(
                "admin", {u"urls": [first, second], u"serial": True})
            group_id = created["group"]["group_id"]
            job_ids = [job["job_id"] for job in created["jobs"]]
            self.assertEqual(len(idle.service._queue), 2)   # 一条都没开跑

            restarted = DownloadService(
                idle.config, idle.store, ShareStub(idle.share),
                lambda: dict(idle.settings), ffmpeg_tool=FakeMergeTool())
            try:
                # _load_jobs 把两条排队任务都读了回来，但串行缓存还是空的
                self.assertEqual(len(restarted._queue), 2)
                self.assertFalse(restarted._group_flags)
                restarted.start()
                peak = self._peak_running(job_ids, service=restarted)
                self.assertEqual(peak, 1)      # 冷缓存也没把两个一起放出去
                jobs = self._wait_all(job_ids, service=restarted)
                for job in jobs:
                    self.assertEqual(job.status, u"done", job.error_message)
                # 闸门确实用到了回读：缓存里现在记着这个组是串行
                self.assertTrue(restarted._group_flags[group_id])
            finally:
                restarted.shutdown(timeout=3)
        finally:
            idle.cleanup()


if __name__ == u"__main__":
    unittest.main()
