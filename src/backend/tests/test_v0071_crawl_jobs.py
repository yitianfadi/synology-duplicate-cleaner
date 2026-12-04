# -*- coding: utf-8 -*-
"""v0071 整站后台采集（``crawls.CatalogCrawlService``）—— 全程离线测试。

被测的是**采集编排**（不是解析层）：入口壳 → 真入口 → 全部分类 → 每类全部页 →
逐条取媒体地址 → 一条一条入库；进度、取消、重启续跑、按分类导入下载组。

站点是 ``http.server`` 起的本地假站点（127.0.0.1，不发真实网络请求）；解析层用
一套按标记工作的**假 catalog**（``fake_catalog()`` 用 ``create=True`` 打桩，缺函数
也不会炸），只有一条 ``test_real_catalog_integration`` 走真 ``dupcleaner.catalog``，
验证这套编排跟真解析层对得上。

八个必测场景对应下面的测试方法：

1. ``test_lifecycle_and_progress``：create → running → done，进度计数对得上；
2. ``test_entrance_shell_to_42_categories_all_pages``：入口壳 → 落地页 → 42 个分类
   → 每类多页，条目全入库；``max_pages`` 留空不会被卡在 50 页；
3. ``test_external_links_filtered_and_counted``：页里混异域广告链接 →
   ``skipped_external`` 有数、不当条目；
4. ``test_safety_cap_and_explicit_limits``：永远有下一页也不会无限翻；
5. ``test_cancel_keeps_collected_items``：跑一半取消 → ``cancelled``，条目留着；
6. ``test_restart_resumes_without_duplicate_rows``：换实例重启 → 未完成任务继续跑，
   不重复入库；
7. ``test_import_groups_per_category``：按分类建下载组、组名=分类名、``serial=True``、
   没可用地址的分类跳过并说明；采完**不会自动下载**；
8. ``test_chinese_entrance_path_is_percent_encoded``：中文入口路径必须
   percent-encode 才能请求（原样请求会 ``UnicodeEncodeError``）。
"""

from __future__ import absolute_import

import contextlib
import http.client
import http.server
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from dupcleaner import catalog, config
from dupcleaner.crawls import CatalogCrawlService
from dupcleaner.downloads import DownloadService
from dupcleaner.errors import ApiError, path_not_allowed
from dupcleaner.store import Store


MEDIA_HOST = u"http://media.example.com"        # 跨域媒体地址（实测就是这样）


# ----------------------------------------------------------------------
# 假站点：登记好的页面按登记表回，没登记的走 dynamic（模拟无限页 / 不存在的页）
# ----------------------------------------------------------------------
def _quoted(path):
    """把路径变成「真要发到线上的样子」：非 ASCII 一律 percent-encode。"""
    return urllib.parse.quote(path or u"", safe=u"/-_~.")


class FakeSiteHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):               # 静音
        pass

    def do_GET(self):
        server = self.server
        server.requests.append(self.path)       # 原样记下请求行里的路径
        path = self.path.split(u"?")[0]
        delay = float(server.delays.get(path, 0.0) or 0.0)
        if delay > 0:
            time.sleep(delay)
        code = int(server.errors.get(path, 0) or 0)
        if code:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = server.pages.get(path)
        if body is None and server.dynamic is not None:
            body = server.dynamic(path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass


class FakeSite(object):
    def __init__(self):
        self.httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), FakeSiteHandler)
        self.httpd.pages = {}
        self.httpd.delays = {}
        self.httpd.errors = {}
        self.httpd.requests = []
        self.httpd.dynamic = None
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
        """路径一律按编码后的样子拼（实测：中文路径不编码根本发不出去）。"""
        return u"http://127.0.0.1:%d%s" % (self.port, _quoted(path))

    def page(self, path, html):
        """登记表也按编码后的路径存：处理请求时比对的就是请求行里的样子。"""
        self.httpd.pages[_quoted(path)] = html
        return self.url(path)

    def requested_paths(self):
        return list(self.httpd.requests)


# ----------------------------------------------------------------------
# 页面素材：只用标记（kind / item / ad / cat / ent / play / media），
# 假解析层照这些标记读，真解析层那条测试另用一套贴近实测站点的标记
# ----------------------------------------------------------------------
def page(kind, body=u"", category=u""):
    return (u'<!DOCTYPE html><html><head>'
            u'<meta name="kind" content="%s">'
            u'<meta name="category" content="%s">'
            u"</head><body>%s</body></html>" % (kind, category,
                                                 body))


def item_anchor(href, title):
    return u'<a class="item" href="%s">%s</a>' % (href, title)


def ad_anchor(href, title):
    return u'<a class="ad" href="%s">%s</a>' % (href, title)


def cat_anchor(href, name, page_key):
    return u'<a class="cat" data-page-key="%s" href="%s">%s</a>' % (
        page_key, href, name)


def entrance_anchor(href):
    return u'<a class="ent" href="%s">进 入</a>' % href


def play_anchor(href):
    return u'<a class="play" href="%s">本集播放</a>' % href


def media_tag(url, kind=u"hls"):
    return u'<meta name="media" content="%s" data-kind="%s">' % (url, kind)


def detail_page(item_id, play_href):
    return page(u"detail", play_anchor(play_href))


def play_page(item_id, media_url=None, media_kind=u"hls"):
    body = media_tag(media_url, media_kind) if media_url else u""
    return page(u"play", body)


def list_page(category, items, ads=(), entrance_hrefs=(), cat_hrefs=()):
    body = u"".join([item_anchor(href, title) for href, title in items]
                    + [ad_anchor(href, title) for href, title in ads]
                    + [entrance_anchor(href) for href in entrance_hrefs]
                    + [cat_anchor(href, name, key)
                       for href, name, key in cat_hrefs])
    return page(u"list", body, category)


def empty_list_page(category=u"空页"):
    return page(u"list", u"", category)


# ----------------------------------------------------------------------
# 假解析层：只认上面的标记，行为照钉死的契约
# ----------------------------------------------------------------------
KIND_RE = re.compile(r'<meta name="kind" content="([^"]*)"')
CATEGORY_RE = re.compile(r'<meta name="category" content="([^"]*)"')
ITEM_RE = re.compile(r'<a class="item" href="([^"]+)">([^<]*)</a>')
AD_RE = re.compile(r'<a class="ad" href="([^"]+)">([^<]*)</a>')
CAT_RE = re.compile(
    r'<a class="cat" data-page-key="([^"]*)" href="([^"]+)">([^<]*)</a>')
ENT_RE = re.compile(r'<a class="ent" href="([^"]+)">')
PLAY_RE = re.compile(r'<a class="play" href="([^"]+)">')
MEDIA_RE = re.compile(
    r'<meta name="media" content="([^"]*)"(?: data-kind="([^"]*)")?')


def _abs(href, base):
    if not href:
        return u""
    return urllib.parse.urljoin(base or u"", href)


def _digits(href):
    last = (urllib.parse.urlsplit(href).path or u"").rstrip(u"/").split(u"/")[-1]
    match = re.search(r"(\d+)", last)
    return match.group(1) if match else u""


def fake_classify(page_html, page_url=u""):
    kind = KIND_RE.search(page_html or u"")
    category = CATEGORY_RE.search(page_html or u"")
    return {u"kind": kind.group(1) if kind else u"unknown",
            u"items": fake_extract_items(page_html, page_url),
            u"categories": fake_extract_categories(page_html, page_url),
            u"entrances": fake_extract_entrances(page_html, page_url),
            u"category": category.group(1) if category else u""}


def fake_extract_items(page_html, page_url=u""):
    """条目链接和广告链接都当条目返回：同域过滤该把广告剔掉。"""
    out = []
    for regex in (ITEM_RE, AD_RE):
        for href, title in regex.findall(page_html or u""):
            absolute = _abs(href, page_url)
            out.append({u"item_id": _digits(absolute),
                        u"title": title,
                        u"detail_url": absolute,
                        u"play_url": u"",
                        u"cover_url": u""})
    return out


def fake_extract_categories(page_html, page_url=u""):
    out = []
    for key, href, name in CAT_RE.findall(page_html or u""):
        absolute = _abs(href, page_url)
        out.append({u"url": absolute, u"name": name,
                    u"page_key": key or _page_key(absolute)})
    return out


def fake_extract_entrances(page_html, page_url=u""):
    """返回**解码后**的中文路径（真解析层就是这么返回的，编码由调用方做）。"""
    seen = []
    for href in ENT_RE.findall(page_html or u""):
        absolute = urllib.parse.unquote(_abs(href, page_url))
        if absolute and absolute not in seen:
            seen.append(absolute)
    return seen


def _page_key(url):
    parts = urllib.parse.urlsplit(url or u"")
    path = re.sub(r"-\d+(?=\.html?$)", u"", parts.path or u"")
    return u"%s%s" % (parts.netloc, path)


def fake_same_host(link_url, base_url):
    link = urllib.parse.urlsplit(link_url or u"")
    base = urllib.parse.urlsplit(base_url or u"")
    return bool(link.netloc) and link.netloc.lower() == base.netloc.lower()


def fake_filter_same_host(urls, base_url):
    kept = []
    skipped = 0
    for url in urls or []:
        absolute = _abs(url, base_url)
        if absolute and fake_same_host(absolute, base_url):
            kept.append(absolute)
        else:
            skipped += 1
    return kept, skipped


def fake_next_page_url(url):
    """纯靠地址形态推下一页：``x.html → x-2.html → x-3.html ...``（永不说停）。"""
    parts = urllib.parse.urlsplit(url or u"")
    path = parts.path or u""
    match = re.match(r"^(?P<head>.+)-(?P<num>\d+)(?P<tail>\.html?)$", path)
    if match:
        path = u"%s-%d%s" % (match.group("head"), int(match.group("num")) + 1,
                             match.group("tail"))
    elif path.endswith(u".html"):
        path = path[:-len(u".html")] + u"-2.html"
    elif path.endswith(u".htm"):
        path = path[:-len(u".htm")] + u"-2.htm"
    else:
        return u""
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path,
                                    parts.query, u""))


def fake_play_url_candidates(detail_html, detail_url=u""):
    out = []
    for href in PLAY_RE.findall(detail_html or u""):
        absolute = _abs(href, detail_url)
        if absolute and absolute not in out:
            out.append(absolute)
    return out


def fake_resolve_media(page_html, page_url=u""):
    match = MEDIA_RE.search(page_html or u"")
    if not match or not match.group(1):
        return {u"kind": u"", u"media_url": u"", u"title": u""}
    return {u"kind": match.group(2) or u"hls",
            u"media_url": match.group(1), u"title": u""}


FAKE_CATALOG = {
    u"classify_page": fake_classify,
    u"extract_items": fake_extract_items,
    u"extract_categories": fake_extract_categories,
    u"extract_entrances": fake_extract_entrances,
    u"same_host": fake_same_host,
    u"filter_same_host": fake_filter_same_host,
    u"next_page_url": fake_next_page_url,
    u"play_url_candidates": fake_play_url_candidates,
    u"resolve_media": fake_resolve_media,
}


@contextlib.contextmanager
def fake_catalog():
    """把解析层九个函数按契约形状换成假实现。

    用 ``create=True``：解析层少哪个函数都照样打桩，测试不会因对面还没
    实现某个函数而挂掉（契约先钉死、实现并行推进）。
    """
    stack = contextlib.ExitStack()
    try:
        for name, impl in sorted(FAKE_CATALOG.items()):
            stack.enter_context(mock.patch(
                u"dupcleaner.catalog.%s" % name, new=impl, create=True))
        yield
    finally:
        stack.close()


# ----------------------------------------------------------------------
# 站点装配：入口壳 → 落地页（分类导航）→ 每类多页 → 每条 detail / play
# ----------------------------------------------------------------------
def build_site(site, categories, pages=2, per_page=3, ads=0, tail=u"empty",
               media_missing=(), entrance_shell=True, landing=u"/nav/index.html"):
    """在假站点上搭一个可预测的目录站。

    ``categories``：``[(目录名, 分类名), ...]``；分类列表页是
    ``/<目录>/<编号>.html``、``/<目录>/<编号>-2.html``…（实测就是这个形态）。
    ``tail``：``empty`` = 下一页不存在时回 200 空列表（实测行为）；
    ``fresh`` = 任何一页都有全新条目（永远翻不完，用来看安全阈值）。
    ``ads``：每页掺几条异域广告链接。``media_missing``：这些目录的播放页解不出
    媒体地址（条目照样入库，只是没有可下载地址）。

    返回这趟的期望值，测试直接拿它对计数。
    """
    plan = []
    media = {}
    unresolved = []
    next_id = [1000]

    def new_id():
        next_id[0] += 1
        return str(next_id[0])

    def add_item(key, category, page_no, index, item_id=None):
        item_id = item_id or new_id()
        detail_href = site.url(u"/movie/%s.html" % item_id)
        play_href = site.url(u"/play/%s.html" % item_id)
        site.page(u"/movie/%s.html" % item_id, detail_page(item_id, play_href))
        if key in media_missing:
            site.page(u"/play/%s.html" % item_id, play_page(item_id, None))
            unresolved.append(item_id)
        else:
            media_url = u"%s/hls/%s/index.m3u8" % (MEDIA_HOST, item_id)
            site.page(u"/play/%s.html" % item_id, play_page(item_id, media_url))
            media[item_id] = media_url
        return (detail_href, u"%s 第%d页第%d条" % (category, page_no, index + 1)), \
            (u"/movie/%s.html" % item_id, u"%s 第%d页第%d条"
             % (category, page_no, index + 1))

    cat_hrefs = []
    for position, (key, name) in enumerate(categories):
        base = 100 + position
        first = u"/%s/%d.html" % (key, base)
        cat_hrefs.append((first, name, u"%s/%d.html" % (key, base)))

    # 根地址：入口壳（只有跳转，整页没有分类链接）；落地页给分类导航
    if entrance_shell:
        site.page(u"/", list_page(
            u"首页", [], entrance_hrefs=[landing]))
    site.page(landing, list_page(u"全部", [], cat_hrefs=cat_hrefs))

    expected_pages = 0
    for position, (key, name) in enumerate(categories):
        base = 100 + position
        for page_no in range(1, pages + 1):
            path = u"/%s/%d.html" % (key, base)
            if page_no > 1:
                path = u"/%s/%d-%d.html" % (key, base, page_no)
            items = []
            for index in range(per_page):
                _, anchor = add_item(key, name, page_no, index)
                items.append(anchor)
            page_ads = []
            for index in range(ads):
                page_ads.append((u"http://ads.example.com/x/detail/%d.html"
                                 % (position * 100 + page_no * 10 + index),
                                 u"百家娱乐城"))
            site.page(path, list_page(name, items, ads=page_ads))
        expected_pages += pages

    dirs = {key for key, _name in categories}

    def dynamic(path):
        """没登记的地址：条目页现补，分类页按 tail 决定是空页还是永远有新条目。"""
        clean = path.split(u"?")[0]
        if clean.startswith(u"/movie/"):
            item_id = _digits(clean)
            if not item_id:
                return None
            return detail_page(item_id, site.url(u"/play/%s.html" % item_id))
        if clean.startswith(u"/play/"):
            item_id = _digits(clean)
            if not item_id:
                return None
            media_url = u"%s/hls/%s/index.m3u8" % (MEDIA_HOST, item_id)
            media.setdefault(item_id, media_url)
            return play_page(item_id, media_url)
        head = clean.strip(u"/").split(u"/")[0]
        if head not in dirs:
            return None
        if tail != u"fresh":
            return empty_list_page(u"%s 不存在的页" % head)
        match = re.search(r"-(\d+)\.html$", clean)
        page_no = int(match.group(1)) if match else 2
        items = []
        for index in range(per_page):
            anchor = add_item(head, head, page_no, index,
                              item_id=str(900000 + page_no * 100 + index))
            items.append(anchor[1])
        return list_page(head, items)

    site.httpd.dynamic = dynamic
    total = len(categories) * pages * per_page
    return {u"categories": list(categories),
            u"total": total,
            u"pages_done": (expected_pages + len(categories))
                           if tail != u"fresh" else None,
            u"resolved": total if not media_missing else sum(
                1 for key, _n in categories
                if key not in media_missing) * pages * per_page,
            u"failed": 0 if not media_missing else len(
                [1 for key, _n in categories if key in media_missing]
            ) * pages * per_page,
            u"landing": site.url(landing),
            u"media": media,
            u"ids": set(media) | set(unresolved)}


# ----------------------------------------------------------------------
# 测试台：Store + 假共享目录 + 采集服务（可选带一个真 DownloadService）
# ----------------------------------------------------------------------
class CrawlHarness(object):
    """采集服务的测试台。``downloads=True`` 时带一个**没起调度线程**的
    ``DownloadService``：``import_groups`` 走真代码入库，但不会真去下载。"""

    def __init__(self, settings=None, downloads=True):
        self.tmpdir = tempfile.mkdtemp(prefix="dc-crawl-")
        self.share = os.path.join(self.tmpdir, "share")
        self.out = os.path.join(self.share, "downloads")
        os.makedirs(self.out, exist_ok=True)
        web = os.path.join(self.tmpdir, "web")
        os.makedirs(web, exist_ok=True)
        with open(os.path.join(web, "index.html"), "w", encoding="utf-8") as f:
            f.write(u"x")
        self.config = config.RuntimeConfig(
            data_dir=os.path.join(self.tmpdir, "data"), web_dir=web,
            dev_mode=True, dev_roots=[self.share], dev_password="devpass",
            environ={})
        self.store = Store(self.config.data_dir)
        self.settings = {
            "download_allow_private": True,
            "download_output_dir": self.out,
            "download_concurrency": 1,
            "download_segment_concurrency": 1,
            "download_retry": 0,
            "download_timeout_sec": 5,
            "download_rate_limit_kbps": 0,
            "download_user_agent": "test-agent",
            "download_referer": "",
            "download_cookie": "",
            "download_proxy": "",
            "download_job_limit": 200,
            "download_min_free_gb": 0,
            "download_skip_existing": False,
            "download_verify_tolerance_sec": 5,
            "download_name_template": "{title}",
            "download_subdir_mode": "none",
            # 页间 / 条间限速设成 0：测试要快（真跑到站点上是 1.5–3 秒）
            "crawl_page_delay_min": 0,
            "crawl_page_delay_max": 0,
            "crawl_item_delay_min": 0,
            "crawl_item_delay_max": 0,
        }
        if settings:
            self.settings.update(settings)
        # 开发机上 /tmp 在禁止前缀里：只放开下载输出目录这一处校验
        self._path_patch = mock.patch(
            "dupcleaner.downloads.check_path_safety",
            lambda path, **_kw: os.path.normpath(str(path)))
        self._path_patch.start()
        self.downloads = None
        if downloads:
            self.downloads = DownloadService(
                self.config, self.store, ShareStub(self.share),
                self._snapshot, ffmpeg_tool=None)
        self.service = CatalogCrawlService(
            self.config, self.store, ShareStub(self.share), self._snapshot,
            download_service=self.downloads)

    def _snapshot(self):
        return dict(self.settings)

    def spawn(self, settings=None, downloads=True):
        """同一个库再开一个实例（模拟进程重启）。"""
        extra = dict(self.settings)
        if settings:
            extra.update(settings)
        child = CrawlHarness.__new__(CrawlHarness)
        child.tmpdir = self.tmpdir
        child.share = self.share
        child.out = self.out
        child.config = self.config
        child.store = Store(child.config.data_dir)   # 新连接：状态只从库里来
        child.settings = extra
        child._path_patch = None
        child.downloads = self.downloads
        child.service = CatalogCrawlService(
            child.config, child.store, ShareStub(child.share),
            child._snapshot, download_service=child.downloads)
        return child

    def create(self, payload):
        return self.service.create(u"admin", payload)

    def start(self):
        self.service.start()
        return self.service

    def job(self, job_id):
        return self.service.detail(u"admin", job_id)[u"job"]

    def progress(self, job_id):
        return self.job(job_id)[u"progress"]

    def wait_final(self, job_id, timeout=90):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.job(job_id)
            if last[u"status"] in (u"done", u"failed", u"cancelled"):
                return last
            time.sleep(0.02)
        raise AssertionError(u"任务没在 %ss 内结束，最后状态 %r progress=%r"
                             % (timeout, (last or {}).get(u"status"),
                                (last or {}).get(u"progress")))

    def wait_items(self, job_id, at_least, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            count = self.store.count_crawl_items(job_id)
            if count >= at_least:
                return count
            time.sleep(0.02)
        raise AssertionError(u"等不到 %d 条，只有 %d 条"
                             % (at_least, self.store.count_crawl_items(job_id)))

    def cleanup(self):
        try:
            self.service.shutdown(timeout=3)
        except Exception:
            pass
        if self._path_patch is not None:
            try:
                self._path_patch.stop()
            except Exception:
                pass
        try:
            self.store.close()
        except Exception:
            pass


class ShareStub(object):
    def __init__(self, root):
        self.root = os.path.abspath(root)

    def share_root(self, path):
        base = os.path.abspath(path)
        if base != self.root and not base.startswith(self.root + os.sep):
            raise path_not_allowed(u"不在共享目录内: %s" % path)
        return {"path": self.root}


class CrawlCase(unittest.TestCase):
    """公共前后置：假站点 + 测试台登记表，tearDown 一律收干净。"""

    def setUp(self):
        self.site = FakeSite().start()
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.cleanup()
        self.harnesses = []
        self.site.stop()

    def harness(self, **kwargs):
        harness = CrawlHarness(**kwargs)
        self.harnesses.append(harness)
        return harness

    def run_to_end(self, harness, payload, timeout=120):
        created = harness.create(payload)
        harness.start()
        job = harness.wait_final(created[u"job"][u"job_id"], timeout=timeout)
        return created[u"job"][u"job_id"], job


# ----------------------------------------------------------------------
# 1 / 2 / 3：生命周期、42 个分类全部页、异域链接过滤
# ----------------------------------------------------------------------
PROGRESS_KEYS = {
    u"status", u"current_category", u"current_page", u"categories_total",
    u"categories_done", u"pages_done", u"items_found", u"items_resolved",
    u"items_failed", u"skipped_external", u"entrance_url", u"stopped_by",
    u"started_epoch", u"finished_epoch",
}

ITEM_KEYS = {
    u"seq", u"category_key", u"category_name", u"page_no", u"item_id",
    u"title", u"detail_url", u"play_url", u"media_url", u"media_kind",
    u"error", u"discovered_epoch",
}


class TestCrawlLifecycle(CrawlCase):

    def test_lifecycle_and_progress(self):
        """create → queued → running → done，进度计数一条条对得上。"""
        expect = build_site(self.site, [(u"c00", u"国产传媒"),
                                        (u"c01", u"中文字幕")],
                            pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job = created[u"job"]
            job_id = job[u"job_id"]
            self.assertTrue(job_id.startswith(u"crawl-"))
            self.assertEqual(job[u"status"], u"queued")
            self.assertEqual(job[u"scope"], u"site")     # 默认整站
            self.assertTrue(job[u"resolve"])            # 默认逐条解媒体地址
            self.assertIsNone(job[u"max_pages"])         # 留空 = 不限
            self.assertIsNone(job[u"max_items"])
            self.assertTrue(PROGRESS_KEYS <= set(job[u"progress"]))

            harness.start()
            job = harness.wait_final(job_id)
            progress = job[u"progress"]
            self.assertEqual(job[u"status"], u"done")
            self.assertEqual(progress[u"status"], u"done")
            self.assertEqual(progress[u"categories_total"], 2)
            self.assertEqual(progress[u"categories_done"], 2)
            self.assertEqual(progress[u"pages_done"], expect[u"pages_done"])
            self.assertEqual(progress[u"items_found"], expect[u"total"])
            self.assertEqual(progress[u"items_resolved"], expect[u"resolved"])
            self.assertEqual(progress[u"items_failed"], 0)
            self.assertEqual(progress[u"skipped_external"], 0)
            self.assertEqual(progress[u"stopped_by"], u"finished")
            self.assertEqual(progress[u"entrance_url"], expect[u"landing"])
            self.assertTrue(progress[u"started_epoch"])
            self.assertTrue(progress[u"finished_epoch"]
                            >= progress[u"started_epoch"])
            self.assertIn(progress[u"current_category"],
                          [u"国产传媒", u"中文字幕"])
            self.assertTrue(job[u"status_label"])
            self.assertTrue(job[u"finished_at"])

            # 步骤流水：发现 + 采集都在，字段名照 avmerge 那套
            steps = job[u"steps"]
            self.assertIn(u"discover", [s[u"key"] for s in steps])
            self.assertIn(u"crawl", [s[u"key"] for s in steps])
            for step in steps:
                self.assertTrue({u"key", u"label", u"status", u"at"}
                                <= set(step), sorted(step))
                self.assertTrue(step[u"label"])

            # 条目全入库、字段名照冻结契约；媒体地址是跨域的，照原样留着
            listed = harness.service.items(u"admin", job_id, page=1,
                                            page_size=10)
            self.assertEqual(listed[u"total"], expect[u"total"])
            self.assertEqual(listed[u"page"], 1)
            self.assertEqual(listed[u"page_size"], 10)
            self.assertEqual(len(listed[u"items"]), 10)
            second = harness.service.items(u"admin", job_id, page=2,
                                           page_size=10)
            self.assertEqual(len(second[u"items"]), 2)
            all_items = listed[u"items"] + second[u"items"]
            for row in all_items:
                self.assertTrue(ITEM_KEYS <= set(row), sorted(row.keys()))
                self.assertTrue(row[u"media_url"].startswith(MEDIA_HOST))
                self.assertNotIn(u"127.0.0.1", row[u"media_url"])
                self.assertEqual(row[u"media_kind"], u"hls")
                self.assertEqual(row[u"error"], u"")
                self.assertTrue(row[u"detail_url"])
                self.assertTrue(row[u"category_name"])
            self.assertEqual(sorted(i[u"item_id"] for i in all_items),
                             sorted(expect[u"ids"]))
            self.assertEqual(harness.store.count_crawl_items(job_id),
                             expect[u"total"])
            # 按分类翻页（前端聚合分类要用 category_key + total）
            one_key = all_items[0][u"category_key"]
            filtered = harness.service.items(u"admin", job_id, page=1,
                                             page_size=50,
                                             category_key=one_key)
            self.assertEqual(filtered[u"total"], 6)
            self.assertEqual({r[u"category_key"] for r in filtered[u"items"]},
                             {one_key})
            # 列表接口：新的在前
            jobs = harness.service.list(u"admin")[u"jobs"]
            self.assertEqual([j[u"job_id"] for j in jobs], [job_id])

    def test_entrance_shell_to_42_categories_all_pages(self):
        """入口壳 → 落地页 → 42 个分类 → 每类 2 页全部翻完，条目一条不落。

        ``max_pages`` 留空时不能被旧同步解析那个 50 页上限卡住：这里页数总和
        远超 50，跑完才算对。
        """
        categories = [(u"c%02d" % index, u"分类%02d" % index)
                      for index in range(42)]
        expect = build_site(self.site, categories, pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            progress = job[u"progress"]
            self.assertEqual(progress[u"categories_total"], 42)
            self.assertEqual(progress[u"categories_done"], 42)
            self.assertEqual(progress[u"items_found"], 252)
            self.assertEqual(progress[u"items_resolved"], 252)
            self.assertEqual(progress[u"pages_done"], 126)   # 每类 2 页 + 1 空页
            self.assertGreater(progress[u"pages_done"], 50)
            self.assertEqual(progress[u"stopped_by"], u"finished")
            self.assertEqual(len(progress[u"categories"]), 42)
            self.assertEqual(harness.store.count_crawl_items(job_id), 252)
            groups = harness.store.crawl_item_groups(job_id)
            self.assertEqual(len(groups), 42)
            for group in groups:
                self.assertEqual(group[u"total"], 6)
                self.assertEqual(group[u"with_media"], 6)
            names = {group[u"category_name"] for group in groups}
            self.assertEqual(names, {u"分类%02d" % i for i in range(42)})
            # 每条都解出了跨域地址（page_size 上限 100，全量要翻页）
            rows = []
            page_no = 1
            while True:
                batch = harness.service.items(u"admin", job_id,
                                              page=page_no,
                                              page_size=100)
                rows.extend(batch[u"items"])
                if len(rows) >= batch[u"total"]:
                    break
                page_no += 1
            self.assertEqual(len(rows), 252)
            self.assertTrue(all(r[u"media_url"].startswith(MEDIA_HOST)
                                for r in rows))

    def test_external_links_filtered_and_counted(self):
        """一页里混着异域广告链接：不算条目，只进 ``skipped_external``。"""
        expect = build_site(self.site, [(u"c00", u"有码")], pages=2, per_page=2,
                            ads=4)
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            progress = job[u"progress"]
            self.assertEqual(progress[u"items_found"], expect[u"total"])   # 4
            self.assertEqual(progress[u"skipped_external"], 8)            # 4×2 页
            rows = harness.service.items(u"admin", job_id, page=1,
                                         page_size=50)[u"items"]
            self.assertEqual(len(rows), 4)
            for row in rows:
                self.assertIn(u"127.0.0.1", row[u"detail_url"])
                self.assertNotIn(u"ads.example.com", row[u"detail_url"])
            # 广告链接那条 id 没混进条目表
            self.assertNotIn(u"100001", {r[u"item_id"] for r in rows})

    def test_category_scope_crawls_one_category_only(self):
        """``scope=category``：用户直接给分类页，就只翻这一类。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"中文字幕")],
                   pages=2, per_page=3)
        with fake_catalog():
            harness = self.harness()
            target = self.site.url(u"/c01/101.html")
            job_id, job = self.run_to_end(
                harness, {u"url": target, u"scope": u"category"})
            progress = job[u"progress"]
            self.assertEqual(progress[u"categories_total"], 1)
            self.assertEqual(progress[u"categories_done"], 1)
            self.assertEqual(progress[u"items_found"], 6)
            self.assertEqual(progress[u"stopped_by"], u"empty_page")
            rows = harness.service.items(u"admin", job_id, page=1,
                                         page_size=50)[u"items"]
            self.assertEqual({r[u"category_name"] for r in rows},
                             {u"中文字幕"})


class TestCrawlLimits(CrawlCase):
    """4：翻页停止条件 —— 用户上限、安全阈值、永不返回下一页的站。"""

    def test_user_max_pages_wins_over_safety_cap(self):
        build_site(self.site, [(u"c00", u"无限流")], pages=1, per_page=3,
                   tail=u"fresh")
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(
                harness, {u"url": self.site.url(u"/"), u"max_pages": 3,
                          u"resolve": False})
            progress = job[u"progress"]
            self.assertEqual(progress[u"pages_done"], 3)
            self.assertEqual(progress[u"items_found"], 9)
            self.assertEqual(progress[u"stopped_by"], u"max_pages")
            self.assertEqual(job[u"max_pages"], 3)

    def test_max_pages_is_per_category(self):
        """「页数上限（每个分类）」必须**按分类**算，不能把整站卡在第一个分类。

        界面上的文案就是「每个分类」，安全阈值也是每分类 300 页；真站实测过一次
        事故：填 1 页本意是「每类只翻第一页」，任务却只跑了第一个分类就报
        「页数用完」，42 个分类只采到 1 个。三个分类 × 每类 2 页才对。
        """
        build_site(self.site, [(u"c00", u"第一类"), (u"c01", u"第二类"),
                               (u"c02", u"第三类")], pages=4, per_page=3)
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(
                harness, {u"url": self.site.url(u"/"), u"max_pages": 2,
                          u"resolve": False})
            progress = job[u"progress"]
            self.assertEqual(progress[u"categories_total"], 3)
            # 第一个分类撞上限，不能拖死整站：三类都得采到
            self.assertEqual(progress[u"categories_done"], 3)
            self.assertEqual(progress[u"pages_done"], 6)      # 3 类 × 2 页
            self.assertEqual(progress[u"items_found"], 18)    # 6 页 × 3 条
            # 全站跑完了，但确实是被页数上限收住的，界面仍要看得见原因
            self.assertEqual(progress[u"stopped_by"], u"max_pages")
            self.assertEqual(job[u"status"], u"done")

    def test_user_max_items_wins(self):
        build_site(self.site, [(u"c00", u"无限流")], pages=1, per_page=3,
                   tail=u"fresh")
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(
                harness, {u"url": self.site.url(u"/"), u"max_items": 4,
                          u"resolve": False})
            progress = job[u"progress"]
            self.assertEqual(progress[u"items_found"], 4)
            self.assertEqual(progress[u"stopped_by"], u"max_items")

    def test_safety_cap_stops_endless_pagination(self):
        """站点永远给下一页、永远有新条目：只能被安全阈值截停，不能无限翻。"""
        build_site(self.site, [(u"c00", u"无限流")], pages=1, per_page=3,
                   tail=u"fresh")
        with fake_catalog():
            with mock.patch.object(config, u"CRAWL_SAFETY_MAX_PAGES", 4):
                harness = self.harness()
                job_id, job = self.run_to_end(
                    harness, {u"url": self.site.url(u"/"), u"resolve": False},
                    timeout=60)
            progress = job[u"progress"]
            self.assertEqual(progress[u"stopped_by"], u"safety_cap")
            self.assertEqual(progress[u"pages_done"], 4)
            self.assertEqual(job[u"status"], u"done")
            self.assertEqual(harness.store.count_crawl_items(job_id), 12)


# ----------------------------------------------------------------------
# 5 / 6：取消、进程重启后续跑
# ----------------------------------------------------------------------
class _Killed(BaseException):               # 模拟进程被一刀砍掉
    pass


class TestCrawlCancelAndResume(CrawlCase):

    def test_cancel_midway_keeps_collected_items(self):
        """跑到一半取消：状态 cancelled，已采到的条目留着，不丢。"""
        build_site(self.site, [(u"c00", u"无限流")], pages=1, per_page=3,
                   tail=u"fresh")
        with fake_catalog():
            harness = self.harness(settings={u"crawl_page_delay_min": 0.05,
                                             u"crawl_page_delay_max": 0.1})
            created = harness.create({u"url": self.site.url(u"/"),
                                      u"resolve": False})
            job_id = created[u"job"][u"job_id"]
            harness.start()
            harness.wait_items(job_id, 4)

            result = harness.service.cancel(u"admin", job_id)
            mid = result[u"job"]
            self.assertEqual(mid[u"job_id"], job_id)
            # 在跑的任务先显示「取消中」，真退出要等下一个检查点
            self.assertEqual(mid[u"progress"][u"status"], u"cancelling")

            job = harness.wait_final(job_id)
            progress = job[u"progress"]
            self.assertEqual(job[u"status"], u"cancelled")
            self.assertEqual(progress[u"stopped_by"], u"cancelled")
            self.assertIn(u"取消", job[u"message"])
            self.assertGreaterEqual(progress[u"items_found"], 4)
            self.assertEqual(progress[u"items_found"],
                             harness.store.count_crawl_items(job_id))
            rows = harness.service.items(u"admin", job_id, page=1,
                                         page_size=50)[u"items"]
            self.assertEqual(len(rows), progress[u"items_found"])
            self.assertTrue(rows)
            # 已结束的再取消会被挡掉
            with self.assertRaises(ApiError) as caught:
                harness.service.cancel(u"admin", job_id)
            self.assertEqual(caught.exception.code, u"CRAWL_FINISHED")

    def test_cancel_queued_job_never_starts(self):
        """排队中直接取消：不出队再跑，条目是 0，状态 cancelled。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()               # 不起调度线程
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            result = harness.service.cancel(u"admin", job_id)
            self.assertEqual(result[u"job"][u"status"], u"cancelled")
            self.assertEqual(result[u"job"][u"progress"][u"stopped_by"],
                             u"cancelled")
            self.assertEqual(harness.store.count_crawl_items(job_id), 0)
            self.assertEqual(harness.service.counts()[u"queued"], 0)

    def test_restart_resumes_without_duplicate_rows(self):
        """跑一半「进程被砍」：换个实例读库重新排队，接着跑完，条目不重复。

        崩在第 1 个分类采完之后（cursor 还停在第 1 个分类）：续跑会把这一类
        从第 1 页重翻一遍，靠 ``INSERT OR IGNORE`` + ``(category_key, item_id)``
        去重，条目表里一条不多。
        """
        categories = [(u"c00", u"国产传媒"), (u"c01", u"中文字幕"),
                      (u"c02", u"有料")]
        expect = build_site(self.site, categories, pages=2, per_page=2)
        with fake_catalog():
            harness = self.harness()
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            job = harness.service._get(job_id)
            job.set_status(u"running")
            harness.service._persist(job, force=True)

            original = harness.service._crawl_category
            done = []

            def crash_after_first_category(*args, **kwargs):
                reason = original(*args, **kwargs)
                done.append(reason)
                # 真跑起来页间限速 1.5–3 秒，进度早就刷过库了；
                # 这里强制刷一次，才像在断点上的样子
                harness.service._persist(job, force=True)
                raise _Killed()

            harness.service._crawl_category = crash_after_first_category
            with self.assertRaises(_Killed):
                harness.service._execute(job)

            # 崩过之后库里的样子：还在 running、进度停在第一个分类、条目留着
            broken = harness.store.load_crawl_job(job_id)
            self.assertEqual(broken[u"status"], u"running")
            self.assertEqual(broken[u"progress"][u"cursor"][u"category_index"],
                             0)
            self.assertEqual(harness.store.count_crawl_items(job_id), 4)
            # 进度也留在库里：已经翻过 3 页（2 页有条目 + 1 页空页）
            self.assertEqual(broken[u"progress"][u"pages_done"], 3)
            self.assertEqual(broken[u"progress"][u"items_found"], 4)
            harness.store.close()

            # 换个服务实例（同一个库）—— 未跑完的任务自动重新排队
            child = harness.spawn()
            self.harnesses.append(child)
            requeued = child.job(job_id)
            self.assertEqual(requeued[u"status"], u"queued")
            self.assertIn(u"重启", requeued[u"message"])
            self.assertEqual(child.store.count_crawl_items(job_id), 4)

            child.start()
            job = child.wait_final(job_id)
            progress = job[u"progress"]
            self.assertEqual(job[u"status"], u"done")
            self.assertEqual(progress[u"categories_total"], 3)
            self.assertEqual(progress[u"categories_done"], 3)
            self.assertEqual(progress[u"stopped_by"], u"finished")
            # 条目总数正好等于站点上的量：重翻的那一类没多出一条
            self.assertEqual(progress[u"items_found"], expect[u"total"])
            self.assertEqual(child.store.count_crawl_items(job_id), 12)
            keys = child.store.crawl_item_keys(job_id)
            self.assertEqual(len(keys), len(set(keys)))
            self.assertEqual(len(keys), 12)
            # 续跑确实重翻过第一类：3（崩前）+ 1（重翻到全是重复就停）
            # + 后两类各 3 页 = 10，比一趟顺跑（9 页）多一页
            self.assertEqual(progress[u"pages_done"],
                             expect[u"pages_done"] + 1)
            rows = child.service.items(u"admin", job_id, page=1,
                                       page_size=100)[u"items"]
            self.assertEqual(sorted({r[u"item_id"] for r in rows}),
                             sorted(expect[u"ids"]))
            for group in child.store.crawl_item_groups(job_id):
                self.assertEqual(group[u"total"], 4)


# ----------------------------------------------------------------------
# 7：按分类导入下载组
# ----------------------------------------------------------------------
class TestCrawlImport(CrawlCase):

    def _spy(self, harness):
        """在真 ``DownloadService.create`` 外面套一层记录，行为照旧。"""
        calls = []
        original = harness.downloads.create

        def spy(user, payload, *args, **kwargs):
            calls.append((user, dict(payload)))
            return original(user, payload, *args, **kwargs)

        harness.downloads.create = spy
        return calls

    def test_import_groups_per_category_no_auto_download(self):
        """一个分类一个下载组：组名=分类名、serial=True、跨域地址原样交；
        没可用地址的分类跳过并说明；**采完不会自己开始下载**。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"中文字幕"),
                               (u"c02", u"无可用地址")],
                   pages=1, per_page=2, media_missing=(u"c02",))
        with fake_catalog():
            harness = self.harness()
            calls = self._spy(harness)
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            self.assertEqual(job[u"status"], u"done")
            # 采集自己一次都没碰下载服务
            self.assertEqual(calls, [])
            self.assertEqual(harness.store.load_download_groups(limit=50), [])

            result = harness.service.import_groups(u"admin", job_id, {})
            groups = result[u"groups"]
            skipped = result[u"skipped"]
            self.assertEqual([g[u"group_title"] for g in groups],
                             [u"国产传媒", u"中文字幕"])
            self.assertEqual([g[u"url_count"] for g in groups], [2, 2])
            for group in groups:
                self.assertTrue(group[u"group_id"])
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0][u"category_name"], u"无可用地址")
            self.assertIn(u"没有可用的媒体地址", skipped[0][u"reason"])

            self.assertEqual(len(calls), 2)
            for (user, payload) in calls:
                self.assertEqual(user, u"admin")
                self.assertTrue(payload[u"serial"])
                self.assertEqual(payload[u"title"], payload[u"group_title"])
                self.assertEqual(len(payload[u"urls"]), 2)
                for url in payload[u"urls"]:
                    self.assertTrue(url.startswith(MEDIA_HOST))   # 跨域照原样
                    self.assertIn(url, payload[u"titles"])
                    self.assertTrue(payload[u"titles"][url])
            # 真 DownloadService 那边确实落了组
            stored = harness.store.load_download_groups(limit=50)
            self.assertEqual(len(stored), 2)
            self.assertEqual(sorted(g[u"title"] for g in stored),
                             [u"中文字幕", u"国产传媒"])
            self.assertTrue(all(g[u"url_count"] == 2 for g in stored))
            # 建组顺序 = 分类采集顺序
            self.assertEqual([c[1][u"group_title"] for c in calls],
                             [u"国产传媒", u"中文字幕"])

    def test_import_group_prefix_and_selected_categories(self):
        """``group_prefix`` 加前缀；``category_keys`` 只导挑中的那几个。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"中文字幕")],
                   pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            calls = self._spy(harness)
            job_id, _job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            keys = [g[u"category_key"]
                    for g in harness.store.crawl_item_groups(job_id)
                    if g[u"category_name"] == u"中文字幕"]
            result = harness.service.import_groups(
                u"admin", job_id, {u"category_keys": keys,
                                   u"group_prefix": u"12月"})
            self.assertEqual([g[u"group_title"] for g in result[u"groups"]],
                             [u"12月中文字幕"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(result[u"skipped"], [])

    def test_import_splits_over_download_batch_limit(self):
        """一个分类条目太多会超下载组的批量上限：拆成多组、组名带「(第N批)」。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=1, per_page=1)
        with fake_catalog():
            harness = self.harness(settings={u"download_job_limit": 1000})
            calls = self._spy(harness)
            created = harness.create({u"url": self.site.url(u"/")})
            job_id = created[u"job"][u"job_id"]
            key = u"%s/c00/100.html" % (u"127.0.0.1:%d" % self.site.port)
            total = config.DOWNLOAD_BATCH_MAX_ITEMS + 50
            for seq in range(1, total + 1):
                harness.store.add_crawl_item(job_id, seq, {
                    u"seq": seq,
                    u"category_key": key,
                    u"category_name": u"国产传媒",
                    u"page_no": (seq - 1) // 20 + 1,
                    u"item_id": str(20000 + seq),
                    u"title": u"片子 %d" % seq,
                    u"detail_url": u"http://127.0.0.1:%d/movie/%d.html"
                                   % (self.site.port, 20000 + seq),
                    u"play_url": u"",
                    u"media_url": u"%s/hls/%d/index.m3u8"
                                  % (MEDIA_HOST, 20000 + seq),
                    u"media_kind": u"hls",
                    u"error": u"",
                    u"discovered_epoch": time.time(),
                })
            self.assertEqual(harness.store.count_crawl_items(job_id), total)
            result = harness.service.import_groups(u"admin", job_id, {})
            self.assertEqual([g[u"group_title"] for g in result[u"groups"]],
                             [u"国产传媒 (第1批)", u"国产传媒 (第2批)"])
            self.assertEqual([g[u"url_count"] for g in result[u"groups"]],
                             [config.DOWNLOAD_BATCH_MAX_ITEMS, 50])
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(calls[0][1][u"urls"]),
                             config.DOWNLOAD_BATCH_MAX_ITEMS)
            self.assertTrue(all(p[u"serial"] for _u, p in calls))


# ----------------------------------------------------------------------
# 8：中文入口地址必须 percent-encode 才能发请求
# ----------------------------------------------------------------------
class TestCrawlEncoding(CrawlCase):

    def test_chinese_entrance_path_is_percent_encoded(self):
        """入口地址是中文目录（实测就是）：原样发请求会 ``UnicodeEncodeError``，
        采集服务必须先 percent-encode；站点侧收到的是编码后的路径。"""
        landing = u"/力争上游/index.html"
        expect = build_site(self.site, [(u"c00", u"力争上游")], pages=1,
                            per_page=2, landing=landing)
        quoted = urllib.parse.quote(landing)
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            self.assertEqual(job[u"status"], u"done")
            self.assertEqual(job[u"progress"][u"items_found"],
                             expect[u"total"])
            self.assertEqual(job[u"progress"][u"entrance_url"],
                             self.site.url(landing))
            requests = self.site.requested_paths()
            self.assertIn(quoted, requests)          # 请求行里是编码后的地址
            for path in requests:
                self.assertTrue(path.isascii(), path)
                self.assertNotIn(u"力", path)
            # 原样拿中文路径发请求：这就是必须先编码的原因
            conn = http.client.HTTPConnection(u"127.0.0.1", self.site.port)
            try:
                with self.assertRaises(UnicodeEncodeError):
                    conn.request(u"GET", landing)
            finally:
                conn.close()
            # 编码函数本身：有非 ASCII 才编，已经编好的不再动（可重复调用）
            from dupcleaner import crawls
            encoded = u"http://127.0.0.1:%d%s" % (self.site.port, quoted)
            raw = u"http://127.0.0.1:%d%s" % (self.site.port, landing)
            self.assertEqual(crawls._encode_url(raw), encoded)
            self.assertEqual(crawls._encode_url(encoded), encoded)
            self.assertEqual(crawls._encode_url(raw),
                             crawls._encode_url(crawls._encode_url(raw)))


# ----------------------------------------------------------------------
# 入参校验 / 边界
# ----------------------------------------------------------------------
class TestCrawlValidation(CrawlCase):

    def test_create_rejects_bad_input(self):
        harness = self.harness()
        with self.assertRaises(ApiError) as caught:
            harness.create({})
        self.assertEqual(caught.exception.code, u"INVALID_ARGUMENT")
        self.assertEqual(caught.exception.message, u"请提供站点地址")

        with self.assertRaises(ApiError) as caught:
            harness.create({u"url": self.site.url(u"/"), u"scope": u"全站"})
        self.assertIn(u"scope", caught.exception.message)

        with self.assertRaises(ApiError) as caught:
            harness.create({u"url": self.site.url(u"/"),
                            u"categories": u"国产传媒"})
        self.assertIn(u"categories", caught.exception.message)

        # max_pages / max_items：给了就必须落在范围内；留空 = 不限
        for bad in (0, -3, config.CRAWL_SAFETY_MAX_PAGES + 1):
            with self.assertRaises(ApiError) as caught:
                harness.create({u"url": self.site.url(u"/"),
                                u"max_pages": bad})
            self.assertIn(u"max_pages", caught.exception.message)
        with self.assertRaises(ApiError) as caught:
            harness.create({u"url": self.site.url(u"/"), u"max_items": 0})
        self.assertIn(u"max_items", caught.exception.message)

        # 非法协议走 SSRF 那套校验，错误码沿用下载中心的
        with self.assertRaises(ApiError) as caught:
            harness.create({u"url": u"ftp://example.com/"})
        self.assertTrue(caught.exception.code.startswith(u"URL_"),
                        caught.exception.code)
        self.assertEqual(harness.service.counts()[u"queued"], 0)

    def test_private_address_blocked_when_not_allowed(self):
        """私网地址：``download_allow_private`` 关掉就挡住（SSRF 复用下载中心）。"""
        harness = self.harness(settings={u"download_allow_private": False})
        with self.assertRaises(ApiError) as caught:
            harness.create({u"url": u"http://127.0.0.1:%d/" % self.site.port})
        self.assertTrue(caught.exception.code.startswith(u"URL_"),
                        caught.exception.code)
        self.assertEqual(harness.service.counts()[u"queued"], 0)

    def test_first_page_fetch_failure_fails_the_job(self):
        """第一页就抓不到、一条数据都没有：整个任务失败并带上错误码。"""
        self.site.httpd.errors[u"/"] = 503
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            self.assertEqual(job[u"status"], u"failed")
            self.assertTrue(job[u"error_code"])
            self.assertTrue(job[u"error_message"])
            self.assertEqual(job[u"progress"][u"items_found"], 0)

    def test_detail_page_failures_are_per_item_not_fatal(self):
        """个别条目解不出地址：整趟照跑完，失败的进 ``items_failed`` 并留原因。"""
        build_site(self.site, [(u"c00", u"国产传媒"), (u"c01", u"没地址")],
                   pages=1, per_page=2, media_missing=(u"c01",))
        with fake_catalog():
            harness = self.harness()
            job_id, job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            progress = job[u"progress"]
            self.assertEqual(job[u"status"], u"done")
            self.assertEqual(progress[u"items_found"], 4)
            self.assertEqual(progress[u"items_resolved"], 2)
            self.assertEqual(progress[u"items_failed"], 2)
            rows = harness.service.items(u"admin", job_id, page=1,
                                         page_size=50)[u"items"]
            broken = [r for r in rows if not r[u"media_url"]]
            self.assertEqual(len(broken), 2)
            for row in broken:
                self.assertEqual(row[u"category_name"], u"没地址")
                self.assertTrue(row[u"error"])

    def test_items_pagination_caps_page_size(self):
        """``page_size`` 超过 100 挡掉；任务不存在回 NOT_FOUND。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness()
            job_id, _job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            page = harness.service.items(u"admin", job_id, page=1,
                                         page_size=100)
            self.assertEqual(page[u"page_size"], 100)
            with self.assertRaises(ApiError) as caught:
                harness.service.items(u"admin", job_id, page=1, page_size=500)
            self.assertEqual(caught.exception.code, u"INVALID_ARGUMENT")
            with self.assertRaises(ApiError) as caught:
                harness.service.detail(u"admin", u"crawl-000000000000")
            self.assertEqual(caught.exception.code, u"NOT_FOUND")

    def test_import_without_download_service(self):
        """没挂上下载服务时导入要报错，不是默默什么都不做。"""
        build_site(self.site, [(u"c00", u"国产传媒")], pages=1, per_page=2)
        with fake_catalog():
            harness = self.harness(downloads=False)
            job_id, _job = self.run_to_end(harness, {u"url": self.site.url(u"/")})
            with self.assertRaises(ApiError) as caught:
                harness.service.import_groups(u"admin", job_id, {})
            self.assertEqual(caught.exception.code,
                             u"CRAWL_NO_DOWNLOAD_SERVICE")


# ----------------------------------------------------------------------
# 真解析层那条：整套编排要跟真 catalog 对得上（解析层没实现就不跑）
# ----------------------------------------------------------------------
@unittest.skipUnless(all(hasattr(catalog, name)
                         for name in (u"extract_entrances", u"classify_page",
                                      u"extract_categories", u"extract_items",
                                      u"next_page_url",
                                      u"play_url_candidates", u"resolve_media",
                                      u"filter_same_host", u"same_host")),
                     u"解析层还没补齐，这条等对面实现")
class TestRealCatalogIntegration(CrawlCase):
    """用**真** ``dupcleaner.catalog`` 跑一趟：入口壳（JS 里的中文入口）→ 落地页
    分类导航 → 每类两页 → 详情页推播放页 → ``player_aaaa`` 里的跨域 m3u8。

    页面结构照抄实测站点（标题是十进制字符实体、属性顺序不固定、不存在的页回
    200 空列表），素材跟 v0070 那套共用，所以这条测的是「两边对得上」，
    不是「假实现自证自话」。
    """

    def test_end_to_end_with_real_parser(self):
        from tests import test_v0070_catalog_import as v0070

        site = self.site
        cats = [(100, u"国产传媒"), (101, u"中文字幕"), (102, u"有料精品")]
        nav = u"".join(u'<a href="/力争上游/%d.html">%s</a>' % (cid, name)
                       for cid, name in cats)
        expected_media = {}
        failed_ids = set()

        def nav_for(category_id, page_no):
            """分页条：带「-N」后缀的链接是页码，不会被当成分类。"""
            return nav + u'<a href="/力争上游/%d-%d.html">%d</a>' % (
                category_id, page_no + 1, page_no + 1)

        start = 1000
        for position, (cid, name) in enumerate(cats):
            for page_no in (1, 2):
                path = u"/力争上游/%d.html" % cid
                if page_no > 1:
                    path = u"/力争上游/%d-%d.html" % (cid, page_no)
                items = v0070.page_items(start + position * 6
                                         + (page_no - 1) * 3, 3)
                site.page(path, v0070.list_page(
                    name, items, nav_for(cid, page_no)))
                for item in items:
                    item_id = item[u"id"]
                    title = item[u"title"]
                    site.page(u"/detail/%s.html" % item_id,
                              u'<!DOCTYPE html><html><head><title>%s</title>'
                              u'</head><body><ul class="st playpage">'
                              u'<li><a href="/play/%s-1-1.html">全集</a></li>'
                              u'</ul></body></html>' % (title, item_id))
                    if item_id == u"1004":
                        # 实测偶发：播放页在、地址没上传
                        site.page(u"/play/%s-1-1.html" % item_id,
                                  v0070.empty_play_page(item_id))
                        failed_ids.add(item_id)
                        continue
                    media_url = u"%s/hls/%s/index.m3u8" % (MEDIA_HOST, item_id)
                    site.page(u"/play/%s-1-1.html" % item_id,
                              v0070.play_page(title, media_url, item_id))
                    expected_media[item_id] = media_url
        expected_ids = set(expected_media) | failed_ids

        # 根地址：一 KB 的入口壳，真入口只在内联 JS 的字符串数组里（中文目录）
        site.page(u"/", u'<!DOCTYPE html><html><head><meta charset="utf-8">'
                        u'<script type="text/javascript">'
                        u'var entlist=["/力争上游/100.html","/中文字幕/101.html"];'
                        u'window.location.href='
                        u'entlist[Math.floor(Math.random()*entlist.length)];'
                        u'</script></head><body>正在跳转…</body></html>')

        def dynamic(path):
            clean = path.split(u"?")[0]
            if clean.startswith(urllib.parse.quote(u"/力争上游/")):
                # 实测：不存在的页回 200、一条目都没有
                return v0070.list_page(u"空页", [])
            return None

        site.httpd.dynamic = dynamic

        harness = self.harness()
        job_id, job = self.run_to_end(harness, {u"url": site.url(u"/")})
        progress = job[u"progress"]
        self.assertEqual(job[u"status"], u"done",
                         u"%s %s" % (job[u"error_code"], job[u"error_message"]))
        self.assertEqual(progress[u"categories_total"], 3)
        self.assertEqual(progress[u"categories_done"], 3)
        self.assertEqual(progress[u"items_found"], 18)
        self.assertEqual(progress[u"items_resolved"], 18 - len(failed_ids))
        self.assertEqual(progress[u"items_failed"], len(failed_ids))
        self.assertEqual(progress[u"pages_done"], 9)      # 每类 2 页 + 1 空页
        self.assertEqual(progress[u"stopped_by"], u"finished")
        self.assertEqual(
            sorted(c[u"name"] for c in progress[u"categories"]),
            sorted(name for _cid, name in cats))
        # 中文入口：请求行里是编码后的地址
        self.assertIn(urllib.parse.quote(u"/力争上游/100.html"),
                      site.requested_paths())
        rows = harness.service.items(u"admin", job_id, page=1,
                                     page_size=100)[u"items"]
        self.assertEqual(len(rows), 18)
        self.assertEqual(sorted({r[u"item_id"] for r in rows}),
                         sorted(expected_ids))
        for row in rows:
            if row[u"item_id"] in failed_ids:
                self.assertEqual(row[u"media_url"], u"")
                self.assertTrue(row[u"error"])
                continue
            self.assertEqual(row[u"media_url"],
                             expected_media[row[u"item_id"]])
            self.assertEqual(row[u"media_kind"], u"hls")   # 跨域 m3u8 照原样留
            self.assertTrue(row[u"title"])
        # 导入按分类建组，跨域地址照样进下载组
        result = harness.service.import_groups(u"admin", job_id, {})
        self.assertEqual(len(result[u"groups"]), 3)
        self.assertTrue(all(g[u"url_count"] >= 5 for g in result[u"groups"]))
