# -*- coding: utf-8 -*-
"""整站后台采集作业（v0071）。

为什么要有这个模块
------------------
v0070 的 ``DownloadService.parse_catalog`` 是**同步**的：一次 HTTP 请求里翻
1–50 页、取 1–200 条，页面一关成果就没了。实测这类站点的真实形态是：根地址是个
一 KB 出头的**入口壳**（真入口写在内联 JS 的字符串数组里，而且是中文目录），落地
页导航一趟给出 **42 个分类**，每个分类 **11 页以上**（实测 21 页）、每页约 20 条，
全站约 **9000 条** —— 同步接口装不下这种量。本模块把它升级成**后台作业**：

- 用户只交一个地址，后台自己走「入口壳 → 真入口 → 全部分类 → 每分类全部页 →
  每页全部条目」；
- 条目**逐条落库**（``crawl_items``，``seq`` 递增），内存里只留去重用的 seen 集合，
  上万条也不吃内存；
- 页面可以关：进度单独存 ``crawl_jobs.progress_json``，任务不在跑（甚至重启后）
  也读得到；
- 可取消：已采到的条目保留，不删；
- 进程重启自动续跑：未完成任务重新排队，seen 集合与计数从库里重建，同一页重跑
  不会重复入库（``INSERT OR IGNORE`` + ``(job_id, seq)`` 主键）。

串行与限速
----------
整站采集**串行**：一次只跑一个任务、一次只发一个请求。页与页之间随机抖 1.5–3s
（逐条取媒体地址之间再抖 0.4–1.0s），失败退避重试照 ``downloads`` 的写法（第 n 次
失败后睡 1.5×n 秒）。默认**不限页数、不限条数**，只有防死循环的安全阈值
（``config.CRAWL_SAFETY_MAX_PAGES`` / ``CRAWL_SAFETY_MAX_ITEMS`` /
``CRAWL_SAFETY_MAX_CATEGORIES``）；触发时在进度里记 ``stopped_by="safety_cap"``。

失败口径
--------
- 某一页重试完还是抓不到 → **只停这一个分类**（已采到的条目保留），任务接着跑下
  一个分类，进度里 ``errors`` 计数；
- **只有**还没采到任何条目就抓失败（第一页 / 入口页）→ 整个任务 ``failed``。

不做什么
--------
- **不自动开始下载**：采完只是把条目躺在库里，由用户在页面上点「导入」后，
  ``import_groups()`` 一个分类一个下载组地交给 ``DownloadService.create()``；
- 不自己解析 HTML：页面形态、条目、分类、入口、播放候选、媒体地址全归 ``catalog``
  （解析层）；本模块只管发现、抓取、落库、进度、调度。

两个必须记住的实测事实
----------------------
1. **中文路径必须 percent-encode 才能发请求**：``catalog.extract_entrances`` 回的
   是解码后的原始路径（``/力争上游/``），urllib 写请求行时按 latin-1 编码，撞上汉字
   直接抛 ``UnicodeEncodeError``（实测）。所以本模块每次发请求前都过一遍
   ``_encode_url()``：``urllib.parse.quote(path, safe="/-_~.@")``。
2. **真实媒体地址通常不在站点域**（实测列表页在站点自己的 host，解出来的 m3u8 在
   另一个 host，两家毫不相干）。同域过滤**只用在该跟随的页面链接**（入口候选、
   分类导航、分页、
   详情、播放候选）上；``catalog.resolve_media`` 解出来的媒体地址**原样入库**、绝不
   按同域丢弃，交给下载时也照原样交（防盗链靠 referer / cookie 设置）。
"""

from __future__ import absolute_import

import logging
import random
import threading
import time
import urllib.parse
import uuid

from . import catalog
from . import config
from . import downloads
from . import pageparse
from .errors import ApiError, invalid, not_found
from .timeutil import iso_local

logger = logging.getLogger("dupcleaner.crawls")

# 任务状态（与 avmerge / downloads 同一套词，界面直接复用）
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
# v0075：用户手动暂停。**不是终态**（可以「继续」），也**不是活动态**
# （调度器不会自己把它拉起来，重启后照样停在暂停）。
STATUS_PAUSED = "paused"
STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_DONE, STATUS_FAILED,
            STATUS_CANCELLED, STATUS_PAUSED)
FINAL_STATUSES = (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED)
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)

STATUS_LABELS = {
    STATUS_QUEUED: u"排队中",
    STATUS_RUNNING: u"采集中",
    STATUS_DONE: u"已完成",
    STATUS_FAILED: u"失败",
    STATUS_CANCELLED: u"已取消",
    STATUS_PAUSED: u"已暂停",
}

# 步骤名 → 界面文案（progress.steps[].label）
STEP_LABELS = {
    "discover": u"识别入口与分类",
    "crawl": u"逐分类翻页采集",
    "import": u"导入为下载组",
}

# 停止原因 → 界面文案。正常收尾只会是 finished / no_next_page / empty_page /
# no_new_items；safety_cap 是防死循环闸门；fetch_failed 是单个分类抓取失败。
STOP_LABELS = {
    "finished": u"分类全部采完",
    "no_next_page": u"没有下一页",
    "empty_page": u"本页已无条目",
    "no_new_items": u"本页条目都已见过",
    "safety_cap": u"触发安全阈值",
    "max_pages": u"页数用完",
    "max_items": u"条目数用完",
    "fetch_failed": u"页面抓取失败",
    "cancelled": u"已取消",
    "interrupted": u"服务停止，等待重启继续",
}


def _one_line(text, limit=300):
    text = u"%s" % (text if text is not None else u"")
    return u" ".join(text.split())[:limit]


def _absolutize(url, base_url):
    """相对地址按 base 补全；补不成带 host 的 http(s) 地址就返回空串。"""
    raw = str(url or u"").strip()
    if not raw:
        return u""
    try:
        absolute = urllib.parse.urljoin(str(base_url or u""), raw)
    except ValueError:  # pragma: no cover - 地址里有非法字符
        return u""
    parsed = urllib.parse.urlsplit(absolute)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return u""
    return absolute


def _encode_url(url):
    """把地址里非 ASCII 的部分 percent-encode，才能交给 urllib 发请求。

    **实测必须先编码再请求**：真入口是中文目录（``/力争上游/71.html``），而
    ``catalog.extract_entrances`` 回的是解码后的原始路径，urllib 写请求行按 latin-1
    编码，撞上汉字直接抛 ``UnicodeEncodeError``。

    只对 path / query / fragment 做 ``urllib.parse.quote(value,
    safe=config.CRAWL_URL_QUOTE_SAFE)``；**纯 ASCII 的地址原样返回**，否则已经编码
    过的 ``%20`` 会被二次编码成 ``%2520``。主机名交给 urllib / http.client 自己按
    IDNA 处理，这里不碰。
    """
    raw = str(url or u"")
    if not raw:
        return u""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:  # pragma: no cover - 交给下层报错，这里不改写
        return raw
    safe = config.CRAWL_URL_QUOTE_SAFE

    def _quote(value, extra):
        if not value or all(ord(ch) < 128 for ch in value):
            return value                      # 全 ASCII：不动，避免二次编码
        return urllib.parse.quote(value, safe=safe + extra)

    rebuilt = urllib.parse.urlunsplit((
        parsed.scheme, parsed.netloc,
        _quote(parsed.path, u""),
        _quote(parsed.query, u"=&+"),
        _quote(parsed.fragment, u"=&+")))
    return rebuilt or raw


def _page_key_of(url):
    """分类的稳定去重键：``host`` + 去掉「-N」页码后缀的路径（+ 查询串）。

    ``catalog.extract_categories`` 本来就给 ``page_key``；这里只兜自己造的分类
    （``scope=category``、或整站只有一页可用时），口径与解析层一致。
    """
    absolute = _absolutize(url, u"")
    if not absolute:
        return u""
    parsed = urllib.parse.urlsplit(absolute)
    path = parsed.path or u"/"
    name = path.rsplit(u"/", 1)[-1]
    stem = name.split(u".", 1)[0]
    if u"-" in stem:
        head, tail = stem.split(u"-", 1)
        if head.isdigit() and tail.isdigit():   # 71-2.html → 71.html（回到主键）
            path = path[:len(path) - len(name)] + head + u".html"
    key = u"%s%s" % (parsed.netloc.lower(), path)
    if parsed.query:
        key = u"%s?%s" % (key, parsed.query)
    return key


def _name_from_url(url):
    """分类名兜底：取路径里最后一段非编号、非 .html 的段名（中文目录直接能用）。"""
    absolute = _absolutize(url, u"")
    if not absolute:
        return u""
    path = urllib.parse.urlsplit(absolute).path or u""
    segments = [seg for seg in path.split(u"/") if seg]
    for segment in reversed(segments):
        name = urllib.parse.unquote(segment)
        if name.endswith(u".html") or name.endswith(u".htm") or name.isdigit():
            continue
        return name
    return segments[-1] if segments else u""


def _item_id_from_url(url):
    """条目号兜底：地址末段最前面那串数字（与解析层口径一致）。"""
    absolute = _absolutize(url, u"")
    if not absolute:
        return u""
    name = (urllib.parse.urlsplit(absolute).path or u"").rsplit(u"/", 1)[-1]
    digits = u""
    for ch in name:
        if ch.isdigit():
            digits += ch
        else:
            break
    return digits


def _media_of(media):
    """``catalog.resolve_media`` 的返回 → ``(媒体地址, 类型)``。

    实测返回的键是 ``{"kind", "media_url", "title"}``（没有 ``url`` 键），顺带兼容
    ``url`` 这一写法。**不按同域过滤**：媒体地址常在另一个域（实测 m3u8 在
    另一个 host），按同域过滤就一条都不剩了。
    """
    if not isinstance(media, dict):
        return u"", u""
    url = str(media.get("media_url") or media.get("url") or u"").strip()
    kind = str(media.get("kind") or u"").strip()
    if kind == u"direct":                     # 解析层内部词，对外只有 file
        kind = u"file"
    return url, kind


def _new_progress(status=STATUS_QUEUED):
    """进度骨架（字段一次给全，界面不用判缺键）。"""
    return {
        "status": status,
        "current_category": u"",
        "current_page": 0,
        "categories_total": 0,
        "categories_done": 0,
        "pages_done": 0,
        "items_found": 0,
        "items_resolved": 0,
        "items_failed": 0,
        "skipped_external": 0,
        "entrance_url": u"",
        "stopped_by": u"",
        "stopped_label": u"",
        "started_epoch": None,
        "finished_epoch": None,
        "steps": [],
        # 续跑与排障要用的补充字段（界面可以先忽略）
        "categories": [],
        "cursor": {"category_index": 0, "page_no": 0, "url": u""},
        "errors": 0,
        # v0077：行内统计存量（{items, with_media, categories}）。终态任务在
        # _finish 里算好随记录持久化；列表直接读，不再对所有任务做大 GROUP BY。
        "stats": {"items": 0, "with_media": 0, "categories": 0},
    }


# 载荷里可按任务覆写的节流 / 重试字段（v0072：界面上能设，不用改 config）。
PACING_FIELDS = (u"page_delay_min", u"page_delay_max",
                 u"item_delay_min", u"item_delay_max",
                 u"retry", u"play_retry")


def _pacing_number(value, low, high):
    """载荷里的间隔秒数：非数字 / 空 / 负数都当「没填」（返回 None）。

    填了就越界夹到边界内：界面上填错（比如多打两个 0）应该夹住，不该让任务起不来。
    """
    if value in (None, u"") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float(u"inf"), float(u"-inf")):
        return None
    if number < 0:
        return None
    return max(float(low), min(number, float(high)))


def _pacing_count(value, low, high):
    """载荷里的尝试次数：非数字 / 空 / 负数当「没填」；0 与越界夹到 1–5。"""
    if value in (None, u"") or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    if number < 0 or number != number:
        return None
    return max(int(low), min(number, int(high)))


def normalize_pacing(payload):
    """把载荷（或落库记录）里的节流 / 重试字段整理成任务自带的那一份。

    规则（v0072，界面填错不该让任务起不来）：缺省 / ``null`` / 空串 / 非数字 /
    负数 → 该字段留 ``None``，意思是**沿用全局链路**（settings 的 ``crawl_*`` →
    config 常量）；给了就夹到硬边界；同组 ``min > max`` 自动对调。老载荷不带这些
    字段 → 全 ``None``，行为与从前一字不差。重复调用是幂等的。
    """
    if not isinstance(payload, dict):
        payload = {}
    pacing = {
        u"page_delay_min": _pacing_number(
            payload.get(u"page_delay_min"), config.CRAWL_DELAY_MIN_SEC_FLOOR,
            config.CRAWL_DELAY_MAX_SEC_CEIL),
        u"page_delay_max": _pacing_number(
            payload.get(u"page_delay_max"), config.CRAWL_DELAY_MIN_SEC_FLOOR,
            config.CRAWL_DELAY_MAX_SEC_CEIL),
        u"item_delay_min": _pacing_number(
            payload.get(u"item_delay_min"), config.CRAWL_DELAY_MIN_SEC_FLOOR,
            config.CRAWL_DELAY_MAX_SEC_CEIL),
        u"item_delay_max": _pacing_number(
            payload.get(u"item_delay_max"), config.CRAWL_DELAY_MIN_SEC_FLOOR,
            config.CRAWL_DELAY_MAX_SEC_CEIL),
        u"retry": _pacing_count(
            payload.get(u"retry"), config.CRAWL_ATTEMPTS_MIN,
            config.CRAWL_ATTEMPTS_MAX),
        u"play_retry": _pacing_count(
            payload.get(u"play_retry"), config.CRAWL_ATTEMPTS_MIN,
            config.CRAWL_ATTEMPTS_MAX),
    }
    for low_key, high_key in ((u"page_delay_min", u"page_delay_max"),
                              (u"item_delay_min", u"item_delay_max")):
        low = pacing[low_key]
        high = pacing[high_key]
        if low is not None and high is not None and low > high:
            pacing[low_key], pacing[high_key] = high, low   # 填反了就对调
    return pacing


def _pacing_note(pacing):
    """日志用的一句：任务自带的节流 / 重试（没填的字段不提）。"""
    parts = []
    for prefix, label in ((u"page_delay", u"页间隔"), (u"item_delay", u"条间隔")):
        low = pacing.get(prefix + u"_min")
        high = pacing.get(prefix + u"_max")
        if low is not None or high is not None:
            parts.append(u"%s %s~%ss" % (label, u"沿用" if low is None else low,
                                         u"沿用" if high is None else high))
    for key, label in ((u"retry", u"页重试"), (u"play_retry", u"播放页重试")):
        if pacing.get(key) is not None:
            parts.append(u"%s×%d" % (label, pacing[key]))
    return (u"；" + u" ".join(parts)) if parts else u""


class CrawlJob(object):
    """一个整站采集任务（内存态；落库见 ``to_record`` / ``from_record``）。"""

    def __init__(self, job_id, url, scope="site", categories=None, resolve=True,
                 max_pages=None, max_items=None, user="", pacing=None):
        self.job_id = job_id
        self.url = url
        self.scope = scope
        self.categories = list(categories) if categories else None
        self.resolve = bool(resolve)
        self.max_pages = max_pages                  # None = 不限（只用安全阈值）
        self.max_items = max_items
        # v0072：任务自带的节流 / 重试；某项是 None 就沿用全局（settings → config）
        self.pacing = normalize_pacing(pacing)
        self.user = user or u""
        self.status = STATUS_QUEUED
        self.message = u""
        self.error_code = u""
        self.error_message = u""
        self.created_epoch = time.time()
        self.started_epoch = None
        self.finished_epoch = None
        self.updated_epoch = self.created_epoch
        self.progress = _new_progress(STATUS_QUEUED)
        self._cancel = threading.Event()
        # v0075：用户暂停（区别于停机中断：暂停后重启仍停在暂停）
        self._pause = threading.Event()
        # v0075：任务被删掉了——_persist / _finish 看到就不落库，
        # 免得在跑的线程收尾时把记录又写回去（删完复活）
        self.deleted = False
        # v0074：停机中断（服务要停了）与「用户取消」是两回事——中断保留进度、
        # 回队列等重启接着跑；取消是终态，条目留着但任务不再跑。
        self._interrupt = threading.Event()
        self._last_persist = 0.0
        # 只活在一次执行里、不落库的运行期状态（重启后从库里重建）
        self._seen = set()                          # (category_key, item_id)
        self._next_seq = 1

    # -- 状态 ----------------------------------------------------------
    @property
    def finished(self):
        return self.status in FINAL_STATUSES

    def cancel_requested(self):
        return self._cancel.is_set()

    def request_cancel(self):
        self._cancel.set()
        self._pause.clear()

    def pause_requested(self):
        return self._pause.is_set()

    def request_pause(self):
        """用户暂停：下一个检查点退出，进度留着，状态落 ``paused``。"""
        self._pause.set()

    def clear_pause(self):
        self._pause.clear()

    def interrupt_requested(self):
        return self._interrupt.is_set()

    def request_interrupt(self):
        """服务停机：让采集在下一个检查点退出，但**不算取消**（进度留着续跑）。"""
        self._interrupt.set()

    def set_status(self, status):
        """状态改一处，进度里同步一份（进度单独落库，界面只看进度）。"""
        self.status = status
        self.progress["status"] = status

    def step(self, key, status="running", detail=None):
        entry = {"key": key, "label": STEP_LABELS.get(key, key),
                 "status": status, "at": time.time()}
        if detail:
            entry["detail"] = _one_line(detail, 200)
        steps = list(self.progress.get("steps") or [])
        steps.append(entry)
        self.progress["steps"] = steps[-30:]

    # -- 回参 / 落库 / 重建 --------------------------------------------
    def snapshot(self, include_detail=False):
        """给界面的样子；``progress`` 原样回（字段与文档一致）。"""
        progress = dict(self.progress)
        progress["stopped_label"] = STOP_LABELS.get(
            progress.get("stopped_by") or u"", u"")
        data = {
            "job_id": self.job_id,
            "status": self.status,
            "status_label": STATUS_LABELS.get(self.status, self.status),
            "url": self.url,
            "scope": self.scope,
            "categories": list(self.categories or []),
            "resolve": bool(self.resolve),
            "max_pages": self.max_pages,
            "max_items": self.max_items,
            "user": self.user,
            "message": self.message,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "created_epoch": self.created_epoch,
            "started_epoch": self.started_epoch,
            "finished_epoch": self.finished_epoch,
            "created_at": iso_local(self.created_epoch),
            "started_at": iso_local(self.started_epoch),
            "finished_at": iso_local(self.finished_epoch),
            "progress": progress,
        }
        # 载荷可见字段：回任务自己填的值（None = 这一项跟随全局）
        data.update(self.pacing_view())
        if include_detail:
            data["steps"] = list(self.progress.get("steps") or [])
            data["plan"] = [dict(cat) for cat in
                            (self.progress.get("categories") or [])
                            if isinstance(cat, dict)]
        return data

    def pacing_view(self):
        """载荷那 6 个字段的当前值（``None`` = 这一项跟随全局）。"""
        return dict((key, self.pacing.get(key)) for key in PACING_FIELDS)

    def to_record(self):
        return {
            "job_id": self.job_id,
            "status": self.status,
            "url": self.url,
            "scope": self.scope,
            "categories": list(self.categories or []),
            "resolve": bool(self.resolve),
            "max_pages": self.max_pages,
            "max_items": self.max_items,
            "user": self.user,
            "message": self.message,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "created_epoch": self.created_epoch,
            "started_epoch": self.started_epoch,
            "finished_epoch": self.finished_epoch,
            "updated_epoch": self.updated_epoch,
            "pacing": dict(self.pacing),        # v0072：随任务走，重启续跑不退回全局
            "progress": dict(self.progress),
        }

    @classmethod
    def from_record(cls, record):
        """从库里的记录重建（``payload_json`` + ``progress_json`` 已合并成 record）。"""
        job = cls(
            str(record.get("job_id") or u""),
            str(record.get("url") or u""),
            scope=str(record.get("scope") or config.CRAWL_SCOPE_DEFAULT),
            categories=record.get("categories") or None,
            resolve=bool(record.get("resolve", config.CRAWL_RESOLVE_DEFAULT)),
            max_pages=record.get("max_pages"),
            max_items=record.get("max_items"),
            user=str(record.get("user") or u""),
            pacing=record.get("pacing"))
        job.status = str(record.get("status") or STATUS_QUEUED)
        job.message = str(record.get("message") or u"")
        job.error_code = str(record.get("error_code") or u"")
        job.error_message = str(record.get("error_message") or u"")
        for key in ("created_epoch", "started_epoch", "finished_epoch",
                    "updated_epoch"):
            value = record.get(key)
            try:
                value = float(value) if value else None
            except (TypeError, ValueError):
                value = None
            setattr(job, key, value)
        if not job.created_epoch:
            job.created_epoch = time.time()
        if not job.updated_epoch:
            job.updated_epoch = job.created_epoch
        merged = _new_progress(job.status)
        progress = record.get("progress")
        if isinstance(progress, dict):
            merged.update(progress)
        merged["status"] = job.status
        merged["steps"] = [entry for entry in (merged.get("steps") or [])
                           if isinstance(entry, dict)][-30:]
        job.progress = merged
        if job.status in FINAL_STATUSES:
            job._cancel.set()
        return job


class _JobCancelled(Exception):
    """任务被取消（照 avmerge / downloads 的写法：抛异常跳出采集循环）。"""


class _JobInterrupted(Exception):
    """服务停机打断（v0074）：跳出采集循环，但任务回队列等重启续跑。"""


class _JobPaused(Exception):
    """用户暂停（v0075）：跳出采集循环，状态落 ``paused``，等「继续」。"""


def make_job_id():
    """``crawl-`` + 12 位十六进制：能过 ``config.SAFE_ID_RE``，也能落库。"""
    return "crawl-" + uuid.uuid4().hex[:12]


class CatalogCrawlService(object):
    """整站采集作业服务（生命周期与写法照 ``avmerge.AVMergeService``）。

    注入 ``download_service`` 只为了 ``import_groups()`` 交付下载组；采集本身不碰
    下载，**采完绝不会自动开始下载**（那是用户点「导入」之后的事）。
    """

    def __init__(self, runtime_config, store, share_service, settings_provider,
                 download_service=None):
        self.runtime_config = runtime_config
        self.store = store
        self.share = share_service
        self._settings = (settings_provider if callable(settings_provider)
                          else (lambda: {}))
        self._downloads = download_service
        self._lock = threading.RLock()
        self._jobs = {}
        self._queue = []
        self._running = {}
        self._stop = threading.Event()
        self._dispatcher = None
        self._load_jobs()

    # -- 生命周期 ------------------------------------------------------
    def start(self):
        if self._dispatcher is not None:
            return
        self._stop.clear()
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, name="crawl-dispatch", daemon=True)
        self._dispatcher.start()
        logger.info(u"整站采集调度已启动（整站串行，同时只跑一个任务）")

    def shutdown(self, timeout=5.0):
        """停机（v0074 起）：在跑的采集任务**中断而不是取消**——进度留在库里、
        状态回 ``queued``，服务重启后自动接着跑。用户点「取消」才是终态。

        等线程退出的上限还是 ``timeout``：超了就放手（线程是 daemon，进程退了
        也就退了；库里状态还是 running，重启照样重新排队）。
        """
        self._stop.set()
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.status == STATUS_RUNNING:
                job.request_interrupt()
        deadline = time.time() + max(0.5, float(timeout))
        with self._lock:
            threads = list(self._running.values())
        for thread in threads:
            thread.join(max(0.1, deadline - time.time()))
        self._dispatcher = None

    def _load_jobs(self):
        """重启恢复：未完成的（running / queued）重新排队，接着跑。

        进度在 ``progress_json`` 里、条目在 ``crawl_items`` 里，都不在内存里丢；
        seen 集合与计数在执行前由 ``_resume_state`` 从库里重建。
        """
        try:
            records = self.store.load_crawl_jobs(limit=1000)
        except Exception:
            logger.exception(u"采集任务加载失败")
            records = []
        for record in records:
            if record.get("status") in (STATUS_RUNNING, STATUS_QUEUED):
                record["status"] = STATUS_QUEUED
                record["message"] = u"服务重启，重新排队"
                progress = record.get("progress")
                if isinstance(progress, dict):
                    progress["status"] = STATUS_QUEUED
            try:
                job = CrawlJob.from_record(record)
            except Exception:  # pragma: no cover - 坏记录不该拖垮启动
                logger.exception(u"采集任务记录损坏，已跳过")
                continue
            self._jobs[job.job_id] = job
            if job.status == STATUS_QUEUED:
                self._queue.append(job.job_id)

    def apply_settings(self, settings=None):
        """设置变更即时生效（限速 / 重试都在每次抓取时现读，这里只回显当前值）。"""
        del settings
        return self._pacing(self._settings_snapshot())

    # -- 设置读取（键都不强制存在：缺了就退回 config 里的常量）------------
    def _settings_snapshot(self):
        try:
            settings = self._settings() or {}
        except Exception:
            settings = {}
        return settings if isinstance(settings, dict) else {}

    def _float_setting(self, settings, key, default, low, high):
        try:
            value = float(settings.get(key))
        except (TypeError, ValueError):
            return default
        return max(low, min(value, high))

    def _int_setting(self, settings, key, default, low, high):
        try:
            value = int(settings.get(key))
        except (TypeError, ValueError):
            return default
        return max(low, min(value, high))

    def _pacing(self, settings, job=None):
        """页间 / 条目间抖动秒数：**任务自带的值优先**，没填才走 ``crawl_*`` → config。

        测试可以把这些键设成 0，跑得快。只填了一头时可能与全局的另一头凑出
        ``min > max``（例如任务填 10 秒、全局上限 3 秒），一律对调而不是悄悄拉长。
        """
        page_min = self._float_setting(
            settings, "crawl_page_delay_min", config.CRAWL_PAGE_DELAY_MIN_SEC,
            0.0, 60.0)
        page_max = self._float_setting(
            settings, "crawl_page_delay_max", config.CRAWL_PAGE_DELAY_MAX_SEC,
            0.0, 120.0)
        item_min = self._float_setting(
            settings, "crawl_item_delay_min", config.CRAWL_ITEM_DELAY_MIN_SEC,
            0.0, 30.0)
        item_max = self._float_setting(
            settings, "crawl_item_delay_max", config.CRAWL_ITEM_DELAY_MAX_SEC,
            0.0, 60.0)
        pacing = getattr(job, "pacing", None) or {}
        if pacing.get(u"page_delay_min") is not None:
            page_min = float(pacing[u"page_delay_min"])
        if pacing.get(u"page_delay_max") is not None:
            page_max = float(pacing[u"page_delay_max"])
        if pacing.get(u"item_delay_min") is not None:
            item_min = float(pacing[u"item_delay_min"])
        if pacing.get(u"item_delay_max") is not None:
            item_max = float(pacing[u"item_delay_max"])
        if page_min > page_max:
            page_min, page_max = page_max, page_min
        if item_min > item_max:
            item_min, item_max = item_max, item_min
        return {"page": (page_min, page_max), "item": (item_min, item_max)}

    def _attempts(self, settings, job=None):
        """页面 / 播放页的抓取尝试次数：任务自带 > ``crawl_*`` 键 > 下载的 ``download_retry``。"""
        if settings.get("crawl_retry") in (None, u""):
            base = self._int_setting(settings, "download_retry",
                                     config.DOWNLOAD_DEFAULT_RETRY, 0,
                                     config.DOWNLOAD_RETRY_MAX)
            page_attempts, play_attempts = max(1, base + 1), max(1, min(2, base))
        else:
            page_attempts = self._int_setting(settings, "crawl_retry",
                                              config.CRAWL_PAGE_ATTEMPTS, 1, 6)
            play_attempts = self._int_setting(settings, "crawl_play_retry",
                                              config.CRAWL_PLAY_ATTEMPTS, 1, 4)
        pacing = getattr(job, "pacing", None) or {}
        if pacing.get(u"retry") is not None:
            page_attempts = _pacing_count(pacing[u"retry"],
                                          config.CRAWL_ATTEMPTS_MIN,
                                          config.CRAWL_ATTEMPTS_MAX) or 1
        if pacing.get(u"play_retry") is not None:
            play_attempts = _pacing_count(pacing[u"play_retry"],
                                          config.CRAWL_ATTEMPTS_MIN,
                                          config.CRAWL_ATTEMPTS_MAX) or 1
        return page_attempts, play_attempts

    def _job_pacing_view(self, job, settings=None):
        """把「这个任务真正会用的」那组值摊平成与载荷同名的 6 个键（界面回显用）。"""
        settings = self._settings_snapshot() if settings is None else settings
        delays = self._pacing(settings, job)
        page_attempts, play_attempts = self._attempts(settings, job)
        return {
            u"page_delay_min": delays["page"][0],
            u"page_delay_max": delays["page"][1],
            u"item_delay_min": delays["item"][0],
            u"item_delay_max": delays["item"][1],
            u"retry": int(page_attempts),
            u"play_retry": int(play_attempts),
        }

    def defaults(self):
        """界面预填用：当下生效的节流 / 重试值 + 可填的硬边界（不新开路由，搭在
        ``list()`` 的信封里回）。取值链路跟采集一样：``crawl_*`` 键 → config 常量。
        """
        data = self._job_pacing_view(None)
        data.update({
            "delay_min_limit": int(config.CRAWL_DELAY_MIN_SEC_FLOOR),
            "delay_max_limit": int(config.CRAWL_DELAY_MAX_SEC_CEIL),
            "retry_min": int(config.CRAWL_ATTEMPTS_MIN),
            "retry_max": int(config.CRAWL_ATTEMPTS_MAX),
        })
        return data

    def _page_limit(self, settings, job):
        """**单个分类**的页数闸门：用户给了就用用户的（``max_pages``），否则用安全阈值。

        口径必须跟界面上的「页数上限（每个分类）」一致，也跟
        ``CRAWL_SAFETY_MAX_PAGES``（每分类 300 页）一致：撞上限只收住当前这一类，
        整站采集继续跑剩下的分类——不然填一个「每个分类翻 3 页」会变成整站只翻
        3 页、第一个分类之后全都没采。条数上限（``max_items``）才是整个任务的闸门。
        """
        if job.max_pages:
            return int(job.max_pages), "max_pages"
        return (self._int_setting(settings, "crawl_safety_max_pages",
                                  config.CRAWL_SAFETY_MAX_PAGES, 1, 100000),
                "safety_cap")

    def _item_limit(self, settings, job):
        if job.max_items:
            return int(job.max_items), "max_items"
        return (self._int_setting(settings, "crawl_safety_max_items",
                                  config.CRAWL_SAFETY_MAX_ITEMS, 1, 1000000),
                "safety_cap")

    def _category_limit(self, settings):
        return self._int_setting(settings, "crawl_safety_max_categories",
                                 config.CRAWL_SAFETY_MAX_CATEGORIES, 1, 10000)

    def _job_limit(self, settings):
        return self._int_setting(settings, "crawl_job_limit",
                                 config.CRAWL_JOB_LIMIT_DEFAULT, 1, 10000)

    # -- 抓取 ----------------------------------------------------------
    def _client(self, settings, allow_private):
        """复用 ``downloads._HttpClient``（UA / referer / cookie / 代理 / 超时 / 限速
        全部照下载中心那套 settings 键取）。

        必须用它：实测这类站点对没声明 ``Accept-Encoding`` 的客户端会返回 gzip 正文
        却不带 ``Content-Encoding``，``read_raw`` 已主动声明
        ``config.DOWNLOAD_TEXT_ACCEPT_ENCODING`` 并解压，否则拿到的是乱码（表现为
        「解析不到条目」）。
        """
        kbps = self._int_setting(settings, "download_rate_limit_kbps", 0, 0,
                                 10000000)
        limiter = None
        if kbps > 0:      # 限速键是全局的：开着就一视同仁，页面抓取也不豁免
            limiter = downloads._RateLimiter(kbps * 1024)
        return downloads._HttpClient(
            timeout=float(settings.get("download_timeout_sec")
                          or config.DOWNLOAD_DEFAULT_TIMEOUT_SEC),
            user_agent=settings.get("download_user_agent")
            or config.DOWNLOAD_DEFAULT_USER_AGENT,
            referer=settings.get("download_referer") or u"",
            cookie=settings.get("download_cookie") or u"",
            proxy=settings.get("download_proxy") or u"",
            limiter=limiter,
            allow_private=allow_private)

    def _fetch(self, job, client, url, attempts, settings):
        """抓一页正文：最多 ``attempts`` 次，第 n 次失败后睡 1.5×n 秒（可被取消打断）。

        返回 ``(解码后的正文, 跟随重定向后的最终地址)``；失败抛
        ``downloads.DownloadError``。**发请求前先过 ``_encode_url``**——中文路径不
        编码会抛 ``UnicodeEncodeError``（实测）。``settings`` 留着给限速 / 退避调参。
        """
        del settings
        total = max(1, int(attempts))
        last = None
        for attempt in range(total):
            self._check_cancelled(job)
            request_url = _encode_url(url)
            try:
                raw, headers, final_url = client.read_raw(
                    request_url, limit=config.DOWNLOAD_PAGE_MAX_BYTES)
                body = pageparse.decode_body(
                    raw, headers.get("Content-Type") if headers else u"")
                return body, (final_url or request_url)
            except downloads.DownloadError as exc:
                last = exc
            except Exception as exc:  # pragma: no cover - 兜底也按可重试处理
                last = downloads.DownloadError(
                    "HTTP_STATUS", u"页面读取失败: %s" % exc,
                    {"url": downloads._sanitize_error(str(request_url))})
            if attempt + 1 >= total:
                break
            self._sleep(job, config.CRAWL_RETRY_BASE_SEC * (attempt + 1))
        raise last or downloads.DownloadError("HTTP_STATUS", u"页面读取失败")

    def _sleep(self, job, seconds):
        """限速睡眠：取消 / 暂停 / 停机都能立刻打断，不等满。"""
        if seconds <= 0:
            return
        deadline = time.time() + float(seconds)
        while True:
            self._check_cancelled(job)
            remain = deadline - time.time()
            if remain <= 0:
                return
            if self._stop.wait(min(0.2, remain)):
                return
            if job.pause_requested():
                self._check_cancelled(job)

    # -- 一次执行的骨架 -------------------------------------------------
    def _execute(self, job):
        """跑一个任务：定计划 → 逐分类翻页 → 逐条取媒体地址并落库。"""
        self._check_cancelled(job)
        settings = self._settings_snapshot()
        self._resume_state(job)
        client = self._client(settings,
                              bool(settings.get("download_allow_private")))
        try:
            plan = self._plan(job, client, settings)
            self._crawl(job, client, settings, plan)
        finally:
            try:
                client.close()
            except Exception:  # pragma: no cover
                pass

    def _resume_state(self, job):
        """重建 seen 集合、seq 游标与计数（重启续跑的关键：内存里的全从库里拿）。"""
        try:
            keys = self.store.crawl_item_keys(job.job_id)
        except Exception:
            logger.exception(u"重建采集去重集合失败: %s", job.job_id)
            keys = []
        job._seen = set(keys)
        try:
            job._next_seq = self.store.max_crawl_seq(job.job_id) + 1
        except Exception:  # pragma: no cover
            job._next_seq = 1
        progress = job.progress
        progress["items_found"] = self.store.count_crawl_items(job.job_id)
        progress["items_resolved"] = self.store.count_crawl_items(
            job.job_id, only_media=True)
        progress["items_failed"] = self.store.count_crawl_items(
            job.job_id, only_error=True)

    # -- 发现：入口壳 → 真入口 → 分类导航 --------------------------------
    def _plan(self, job, client, settings):
        """定下这次要采哪些分类，写进 ``progress["categories"]``（续跑要用）。"""
        progress = job.progress
        existing = [cat for cat in (progress.get("categories") or [])
                    if isinstance(cat, dict) and cat.get("url")]
        if existing:
            # 重启续跑：计划不再重新发现（省一次抓取，也不会因站点改版把剩下
            # 的分类换掉），照原计划从 cursor 接着跑
            progress["categories_total"] = len(existing)
            return existing
        self._step(job, "discover", "running", u"读取入口与分类导航")
        page_attempts, _play = self._attempts(settings, job)
        plan = self._discover(job, client, settings, page_attempts)
        wanted = [str(key).strip() for key in (job.categories or [])
                  if str(key).strip()]
        if wanted:
            picked = [cat for cat in plan
                      if cat.get("page_key") in wanted
                      or cat.get("name") in wanted]
            if picked:
                plan = picked
        cap = self._category_limit(settings)
        capped = len(plan) > cap
        if capped:
            plan = plan[:cap]
        progress["categories"] = plan
        progress["categories_total"] = len(plan)
        progress["cursor"] = {"category_index": 0, "page_no": 0, "url": u""}
        if capped:
            progress["stopped_by"] = "safety_cap"
        self._step(job, "discover", "done",
                   u"共 %d 个分类，落地页 %s" % (len(plan),
                                             progress.get("entrance_url")
                                             or u"-"))
        self._touch(job, force=True)
        if not plan:
            raise ApiError("CRAWL_NOTHING_TO_DO",
                           u"这个地址里没找到可采集的分类")
        return plan

    def _discover(self, job, client, settings, page_attempts):
        """跟着入口跳转往下走，直到某一页给出分类导航；返回分类计划。

        实测根地址是一 KB 的壳：整页一个分类链接都没有，真入口只在内联 JS 的字符串
        数组里（**中文目录，必须 percent-encode 后才能请求**）。``catalog.classify_page``
        判成 ``entrance`` 时按 ``entrances`` 候选挨个试（异域广告候选已由解析层剔掉，
        这里再数一次），第一个给出分类导航的就当落地页；最多跳
        ``config.CRAWL_ENTRANCE_MAX_HOPS`` 层。落地页一个分类都没有时，把当前页自己
        当成一个分类（单分类站点 / 用户直接给了列表页）。
        """
        progress = job.progress
        page_url = job.url
        visited = set()
        body = u""
        fetched = u""
        info = {}
        page_delay = self._pacing(settings, job)["page"]
        hops = 0
        while True:
            self._check_cancelled(job)
            try:
                body, fetched = self._fetch(job, client, page_url,
                                            page_attempts, settings)
            except downloads.DownloadError as exc:
                if not visited:
                    # 第一页就抓不到、一条数据都没有：整个任务失败
                    raise ApiError(exc.code, exc.message, details=exc.details)
                raise
            visited.add(fetched)
            info = catalog.classify_page(body, fetched)
            categories = [cat for cat in (info.get("categories") or [])
                          if isinstance(cat, dict) and cat.get("url")]
            if categories:
                break
            entrances = list(info.get("entrances") or [])
            if not entrances:
                entrances = catalog.extract_entrances(body, fetched)
            kept, skipped = catalog.filter_same_host(entrances, fetched)
            self._add_skipped(job, skipped)
            nxt = u""
            for candidate in kept:
                if candidate and candidate not in visited:
                    nxt = candidate
                    break
            if not nxt:
                break                        # 没分类也没入口可跳：这页就是终点
            hops += 1
            if hops > config.CRAWL_ENTRANCE_MAX_HOPS:
                break
            self._sleep(job, random.uniform(*page_delay))
            page_url = nxt                   # 发请求前由 _fetch 里的 _encode_url 编码
        if not fetched:  # pragma: no cover - 循环里必然赋值
            return []
        categories = [cat for cat in (info.get("categories") or [])
                      if isinstance(cat, dict) and cat.get("url")]
        if not categories:
            categories = catalog.extract_categories(body, fetched) or []
        plan = []
        seen_keys = set()
        for cat in categories:
            absolute = _absolutize(cat.get("url"), fetched)
            if not absolute:
                continue
            if not catalog.same_host(absolute, fetched):
                self._add_skipped(job, 1)    # 导航里的异域链接都是广告
                continue
            key = str(cat.get("page_key") or _page_key_of(absolute))
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            plan.append({"page_key": key,
                         "name": str(cat.get("name")
                                     or _name_from_url(absolute) or key),
                         "url": absolute})
        if not plan:
            key = _page_key_of(fetched)
            plan = [{"page_key": key,
                     "name": str(info.get("category")
                                 or _name_from_url(fetched) or key),
                     "url": fetched}]
        if job.scope == "category" and len(plan) > 1:
            # 用户明确说「只采这一类」：哪怕这页导航里列了几十个分类，
            # 也只跑他给的那一页，不多抓别的分类
            own = _page_key_of(job.url)
            picked = [cat for cat in plan if cat.get("page_key") == own]
            if not picked:
                picked = plan[:1]      # 给的是入口页：就拿第一类
            plan = picked
        if not progress.get("entrance_url"):
            progress["entrance_url"] = fetched
        return plan

    # -- 逐分类翻页 -----------------------------------------------------
    def _crawl(self, job, client, settings, plan):
        progress = job.progress
        cursor = progress.get("cursor") or {}
        try:
            index = int(cursor.get("category_index") or 0)
        except (TypeError, ValueError):
            index = 0
        index = max(0, min(index, max(0, len(plan) - 1)))
        progress["categories_done"] = index
        self._step(job, "crawl", "running",
                   u"共 %d 个分类，从第 %d 个开始" % (len(plan), index + 1))
        page_attempts, play_attempts = self._attempts(settings, job)
        limits = {"page": self._page_limit(settings, job),
                  "item": self._item_limit(settings, job)}
        delays = self._pacing(settings, job)
        last_reason = u""
        stopped = u""
        page_capped = u""      # 有分类撞了「每个分类」的页数上限（不终止整站）
        for position in range(index, len(plan)):
            self._check_cancelled(job)
            category = plan[position]
            progress["current_category"] = str(category.get("name") or u"")
            # v0074：续跑要接着**断在哪一页**翻。cursor 里存的是这一类最后抓过的
            # 那一页地址与页号，必须在下面覆盖掉之前先读出来——否则重启后这一类
            # 会从第一页重翻，翻到「全是见过的」就收工，断点之后的页再也没人采。
            before = progress.get("cursor") or {}
            resume_url = u""
            resume_page = 0
            if (position == index
                    and int(before.get("category_index") or 0) == position):
                resume_url = str(before.get("url") or u"")
                try:
                    resume_page = int(before.get("page_no") or 0)
                except (TypeError, ValueError):
                    resume_page = 0
            progress["cursor"] = {"category_index": position, "page_no": 0,
                                  "url": str(category.get("url") or u"")}
            self._touch(job, force=True)
            reason = self._crawl_category(job, client, settings, category,
                                          page_attempts, play_attempts, limits,
                                          delays, resume_url, resume_page)
            last_reason = reason or last_reason
            if reason == "fetch_failed":
                progress["errors"] = int(progress.get("errors") or 0) + 1
            if reason == "page_cap":
                # 页数上限是**每个分类**的闸门（界面文案「页数上限（每个分类）」
                # 就是这个口径，也跟 CRAWL_SAFETY_MAX_PAGES「每分类 300 页」同
                # 口径）：只收住这一类，任务继续跑后面的分类，整站跑完后再把
                # stopped_by 记成这个原因，界面照样看得见「页数用完」。
                if not page_capped:
                    page_capped = limits["page"][1]
            elif reason == "item_cap":
                stopped = limits["item"][1]      # 条数上限才是整个任务的闸门
            progress["categories_done"] = position + 1
            progress["cursor"] = {
                "category_index": position + 1, "page_no": 0,
                "url": str(plan[position + 1].get("url") or u"")
                if position + 1 < len(plan) else u""}
            self._touch(job, force=True)
            if stopped:
                break
            if position + 1 < len(plan):
                self._sleep(job, random.uniform(*delays["page"]))
        if not stopped:
            if page_capped:
                stopped = page_capped            # 每类都被页数上限收住，全站跑完
            elif str(progress.get("stopped_by") or u"") == "safety_cap":
                stopped = "safety_cap"           # 发现阶段分类数就超了闸门
            elif job.scope == "category":
                stopped = last_reason or "finished"
            else:
                stopped = "finished"
        progress["stopped_by"] = stopped
        progress["stopped_label"] = STOP_LABELS.get(stopped, stopped)
        progress["current_page"] = 0
        self._step(job, "crawl", "done", u"%s：共 %d 类 / %d 页 / %d 条" % (
            STOP_LABELS.get(stopped, stopped),
            int(progress.get("categories_done") or 0),
            int(progress.get("pages_done") or 0),
            int(progress.get("items_found") or 0)))
        job.message = u"采集结束（%s）" % STOP_LABELS.get(stopped, stopped)

    def _crawl_category(self, job, client, settings, category, page_attempts,
                        play_attempts, limits, delays, resume_url=u"",
                        resume_page=0):
        """翻完一个分类；返回这一类的停止原因（page_cap / item_cap / 正常原因）。

        ``resume_url`` / ``resume_page``（v0074）：重启续跑时这一类**上次断在哪一页**。
        给了就从那一页接着翻，而且**第一页不因「没有新条目」就收工**——断点那一页
        很可能只采了一半（条目是逐条入库的），这一页重翻一遍：已入库的靠
        ``INSERT OR IGNORE`` 忽略，没入库的补上，然后继续往后的页。断点页抓不下来
        就退回这一类的第一页从头来。

        停止只认四件事：没有下一页 / 本页 0 条目 / 本页条目全是见过的 / 撞页数或
        条目数闸门。实测分页导航只标 1–5、实际 21 页，不存在的页也回 HTTP 200 只是
        0 条目，**所以导航页码一概不信**，只跟着 ``catalog.next_page_url`` 推出来的
        下一页走。抓页失败：这类已经采到过东西就只放弃这一类（``errors`` +1），
        整站还没开张就让任务失败。
        """
        progress = job.progress
        first_url = str(category.get("url") or u"")
        page_url = str(resume_url or u"") or first_url
        key = str(category.get("page_key") or _page_key_of(page_url))
        name = str(category.get("name") or key)
        page_limit = limits["page"][0]
        # 断点续跑：页号从断点接着数（页数闸门按「这一类一共翻过几页」算，
        # 不能因为重启就重新放开），第一页允许「没有新条目」继续往下翻。
        resumed = bool(resume_url)
        pages_here = max(0, int(resume_page or 0)) if resumed else 0
        first_page = True
        visited = set()
        while True:
            self._check_cancelled(job)
            request_url = _encode_url(page_url)
            if request_url in visited:
                return "no_new_items"            # 分页地址打转的兜底
            visited.add(request_url)
            try:
                body, fetched = self._fetch(job, client, page_url,
                                            page_attempts, settings)
            except downloads.DownloadError as exc:
                if resumed and first_page:
                    # 断点页没了（站点改版 / 页面被撤）：退回这一类第一页从头来
                    logger.warning(u"分类 %s 断点页抓不下来，退回第一页: %s", name,
                                   downloads._sanitize_error(str(exc.message)))
                    page_url = first_url
                    pages_here = 0
                    first_page = True
                    resumed = False          # 从头来就不再当断点页处理
                    visited = set()
                    continue
                if pages_here == 0 and not int(progress.get("items_found") or 0):
                    raise ApiError(exc.code, exc.message, details=exc.details)
                logger.warning(u"分类 %s 第 %d 页抓取失败，放弃这一类: %s", name,
                               pages_here + 1,
                               downloads._sanitize_error(str(exc.message)))
                return "fetch_failed"
            # 断点那一页是**重翻**（可能只采了一半），页号沿用断点页的号、不重复计数
            if not (resumed and first_page):
                pages_here += 1
            progress["pages_done"] = int(progress.get("pages_done") or 0) + 1
            progress["current_page"] = pages_here
            progress["cursor"] = {
                "category_index": int((progress.get("cursor") or {})
                                      .get("category_index") or 0),
                "page_no": pages_here, "url": fetched}
            self._touch(job)
            reason = self._harvest(job, client, settings, fetched, body, key,
                                   name, play_attempts, limits, delays)
            if reason:
                if not (resumed and first_page and reason == u"no_new_items"):
                    return reason
                # 断点那一页可能只采了一半（条目逐条入库）：重翻这一页不会重复，
                # 不停，接着往后的页采。``empty_page`` 不在此列——断点页本来就是
                # 空页说明这一类已经采完，再翻下一页只是白跑。
            first_page = False
            if pages_here >= page_limit:
                return "page_cap"
            nxt = _absolutize(catalog.next_page_url(fetched or page_url),
                              fetched or page_url)
            if not nxt:
                return "no_next_page"
            page_url = nxt
            self._sleep(job, random.uniform(*delays["page"]))

    def _harvest(self, job, client, settings, fetched, body, key, name,
                 play_attempts, limits, delays):
        """处理一页里的条目：同域过滤 → 去重 → 逐条取媒体地址 → 逐条写库。

        返回非空表示这一类到此为止（``empty_page`` / ``no_new_items`` / ``item_cap``）。

        **同域过滤只用在条目链接（要跟随的页面）上**：实测一页里混着一堆异域广告
        链接，不过滤就会当成条目、还会跟着跳到别的站；而解出来的媒体地址是跨域的，
        后面绝不再过滤。去重键是 ``(分类 page_key, 条目 item_id)``：实测末尾几页是
        被截断的残页（只有 3 条空锚文本的链接），同一批条目会稳定重复出现，按
        ``item_id`` 判重第二次就停，不会一路翻到几百页。
        """
        progress = job.progress
        raw_items = catalog.extract_items(body, fetched) or []
        if not raw_items:
            return "empty_page"                 # 实测不存在的页也回 200、0 条目
        links = [str(item.get("detail_url") or u"") for item in raw_items
                 if isinstance(item, dict)]
        kept_links, skipped = catalog.filter_same_host(links, fetched)
        self._add_skipped(job, skipped)
        kept = set(kept_links)
        fresh = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            link = _absolutize(item.get("detail_url"), fetched)
            if not link or link not in kept:
                continue                          # 异域广告 / 补不成绝对地址
            item_id = str(item.get("item_id") or _item_id_from_url(link) or u"")
            if not item_id:
                continue
            dedupe = (key, item_id)
            if dedupe in job._seen:
                continue
            job._seen.add(dedupe)
            fresh.append((item_id, link, item))
        if not fresh:
            return "no_new_items"                 # 有条目，但全是见过的
        item_limit = limits["item"][0]
        for position, (item_id, link, item) in enumerate(fresh):
            self._check_cancelled(job)
            info = self._resolve(job, client, settings, item, link,
                                 play_attempts)
            row = {
                "category_key": key,
                "category_name": name,
                "page_no": int(progress.get("current_page") or 0),
                "item_id": item_id,
                "title": info["title"] or str(item.get("title") or u""),
                "detail_url": link,
                "play_url": info["play_url"] or str(item.get("play_url") or u""),
                "media_url": info["media_url"],
                "media_kind": info["media_kind"],
                "error": info["error"],
                "discovered_epoch": time.time(),
            }
            if self._store_item(job, row):
                progress["items_found"] = int(
                    progress.get("items_found") or 0) + 1
                if info["media_url"]:
                    progress["items_resolved"] = int(
                        progress.get("items_resolved") or 0) + 1
                elif info["error"]:
                    progress["items_failed"] = int(
                        progress.get("items_failed") or 0) + 1
            if int(progress.get("items_found") or 0) >= item_limit:
                return "item_cap"
            if job.resolve and position + 1 < len(fresh):
                # 逐条节流是给「每条都要发请求取地址」准备的。``resolve=false`` 时
                # 一页只发 1 个请求，逐条空等 0.4–1 秒会把整站列表模式白白拖慢
                # 好几倍（真站实测 42 类 × 每页 20 条 = 12.4 分钟，其中约 9 分钟
                # 在没发任何请求的情况下空等）。取消检查另有 _check_cancelled。
                self._sleep(job, random.uniform(*delays["item"]))
        return u""

    def _resolve(self, job, client, settings, item, detail_url, play_attempts):
        """逐条取真实媒体地址：详情页 → 播放页候选 → 挨个抓 → ``resolve_media``。

        这一步每条要多发 1–3 个请求（实测全站约 9000 条、约 2 万次请求），所以默认
        开着但很慢；payload 里 ``resolve=false`` 可以只留条目列表。取不到地址只给这
        一条记 ``error``，不算整站失败。媒体地址**照原样留**（实测在另一个域）。

        返回 ``{"media_url", "media_kind", "error", "title", "play_url"}``。
        """
        progress = job.progress
        title = str(item.get("title") or u"")
        result = {"media_url": u"", "media_kind": u"", "error": u"",
                  "title": title, "play_url": u""}
        if not job.resolve:
            return result
        candidates = []
        known = _absolutize(item.get("play_url"), detail_url)
        if known:
            candidates.append(known)
        detail_body = u""
        detail_final = detail_url
        try:
            detail_body, detail_final = self._fetch(job, client, detail_url, 1,
                                                    settings)
        except downloads.DownloadError as exc:
            progress["errors"] = int(progress.get("errors") or 0) + 1
            logger.debug(u"详情页抓取失败: %s",
                         downloads._sanitize_error(str(exc.message)))
        if detail_body:
            extra = catalog.play_url_candidates(detail_body, detail_final) or []
            kept, skipped = catalog.filter_same_host(list(extra), detail_final)
            self._add_skipped(job, skipped)   # 播放候选是「要跟随的页面」，判同域
            for url in kept:
                if url and url not in candidates:
                    candidates.append(url)
        if not candidates:
            result["error"] = u"没有可用的播放页地址"
            return result
        tried = False
        for url in candidates[:2]:
            self._check_cancelled(job)
            try:
                play_body, play_final = self._fetch(job, client, url,
                                                    play_attempts, settings)
                tried = True
            except downloads.DownloadError as exc:
                logger.debug(u"播放页抓取失败: %s",
                             downloads._sanitize_error(str(exc.message)))
                continue
            media = catalog.resolve_media(play_body, play_final or url)
            media_url, media_kind = _media_of(media)
            if not title and isinstance(media, dict) and media.get("title"):
                title = str(media["title"])
                result["title"] = title
            if media_url:
                result["media_url"] = media_url
                result["media_kind"] = media_kind or u"file"
                result["play_url"] = url
                return result
        result["error"] = (u"播放页抓取失败" if not tried
                           else u"没有解析出媒体地址")
        return result

    def _store_item(self, job, row):
        """一条一条写库：``seq`` 在同一任务内递增，主键冲突忽略（重启重跑同一页
        不会重复入库）。返回 True 表示真插进去了。"""
        seq = job._next_seq
        job._next_seq = seq + 1
        try:
            return bool(self.store.add_crawl_item(job.job_id, seq, row))
        except Exception:
            logger.exception(u"采集条目入库失败: %s seq=%s", job.job_id, seq)
            return False

    def _add_skipped(self, job, count):
        """异域链接计数（只统计「被丢掉的页面链接」，不统计媒体地址）。"""
        try:
            count = int(count or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            job.progress["skipped_external"] = int(
                job.progress.get("skipped_external") or 0) + count

    # -- 状态 / 持久化 -------------------------------------------------
    def _step(self, job, key, status="running", detail=None):
        job.step(key, status, detail)
        self._touch(job, force=True)

    def _touch(self, job, force=False):
        job.updated_epoch = time.time()
        self._persist(job, force=force)

    def _persist(self, job, force=False):
        if getattr(job, "deleted", False):
            return
        now = time.time()
        gap = float(config.CRAWL_PROGRESS_FLUSH_SEC)
        if not force and now - getattr(job, "_last_persist", 0.0) < gap:
            return
        job._last_persist = now
        try:
            self.store.save_crawl_job(job.job_id, job.to_record())
        except Exception:
            logger.exception(u"采集任务持久化失败: %s", job.job_id)

    def _persist_dirty_locked(self):
        for job in list(self._jobs.values()):
            self._persist(job)

    def _finish(self, job, status, message):
        if getattr(job, "deleted", False):
            return                      # 任务已删：别把记录写回去
        job.set_status(status)
        job.message = message
        job.progress["stopped_label"] = STOP_LABELS.get(
            job.progress.get("stopped_by") or u"", u"")
        job.finished_epoch = time.time()
        job.progress["finished_epoch"] = job.finished_epoch
        job.updated_epoch = job.finished_epoch
        # v0077：终态前把行内统计算准并随记录持久化，列表之后直接读存量。
        try:
            job.progress["stats"] = self.store.crawl_job_stats(job.job_id)
        except Exception:
            logger.exception(u"采集任务统计计算失败: %s", job.job_id)
        try:
            self.store.save_crawl_job(job.job_id, job.to_record())
        except Exception:
            logger.exception(u"采集任务持久化失败: %s", job.job_id)

    def _check_cancelled(self, job):
        if job.cancel_requested():
            raise _JobCancelled()
        if job.pause_requested():
            raise _JobPaused()
        if job.interrupt_requested():
            raise _JobInterrupted()

    def _prune_locked(self):
        """只清历史**已完成**任务（条目一起删），进行中的不动。"""
        limit = self._job_limit(self._settings_snapshot())
        jobs = sorted(self._jobs.values(),
                      key=lambda job: job.created_epoch or 0)
        finished = [job for job in jobs if job.finished]
        while len(finished) > limit:
            job = finished.pop(0)
            self._jobs.pop(job.job_id, None)
            try:
                self.store.delete_crawl_job(job.job_id)
            except Exception:
                logger.exception(u"清理采集任务失败: %s", job.job_id)

    # -- 调度（整站串行：同时只跑一个任务、一次只发一个请求）-------------
    def _dispatch_loop(self):
        while not self._stop.wait(0.3):
            try:
                self._dispatch_once()
            except Exception:
                logger.exception(u"采集调度循环异常")

    def _dispatch_once(self):
        with self._lock:
            if self._running:
                self._persist_dirty_locked()
                return                        # 已有任务在跑：整站串行
            while self._queue:
                job_id = self._queue.pop(0)
                job = self._jobs.get(job_id)
                if job is None or job.status != STATUS_QUEUED:
                    continue
                job.set_status(STATUS_RUNNING)
                # v0074：重新开跑就把「上次是停机打断」的标记清掉，
                # 不然界面在跑的时候还挂着「服务停止，等待重启继续」
                if job.progress.get("stopped_by") == "interrupted":
                    job.progress["stopped_by"] = u""
                    job.progress["stopped_label"] = u""
                job.started_epoch = job.started_epoch or time.time()
                job.progress["started_epoch"] = job.started_epoch
                job.updated_epoch = job.started_epoch
                job._last_persist = 0.0
                thread = threading.Thread(
                    target=self._run_job, args=(job,),
                    name="crawl-%s" % job.job_id, daemon=True)
                self._running[job.job_id] = thread
                thread.start()
                logger.info(u"开始采集任务 %s: %s", job.job_id, job.url)
                break                         # 一轮只起一个
            self._persist_dirty_locked()

    def _run_job(self, job):
        try:
            self._execute(job)
            if job.cancel_requested():
                self._finish(job, STATUS_CANCELLED, u"已取消，已采到的条目保留")
            else:
                self._finish(job, STATUS_DONE, job.message or u"采集完成")
        except _JobCancelled:
            job.progress["stopped_by"] = "cancelled"
            self._finish(job, STATUS_CANCELLED, u"已取消，已采到的条目保留")
        except _JobPaused:
            # v0075：用户暂停——进度留着，状态落 paused，等点「继续」。
            # 不走 _finish，所以不算终态、也不会被历史清理删掉。
            logger.info(u"采集任务 %s 已暂停（保留 %d 条）", job.job_id,
                        int(job.progress.get("items_found") or 0))
            job.set_status(STATUS_PAUSED)
            job.progress["stopped_by"] = u"paused"
            job.progress["stopped_label"] = u"已暂停"
            job.progress["finished_epoch"] = None
            job.message = u"已暂停，进度已保留"
            job.updated_epoch = time.time()
            self._persist(job, force=True)
        except _JobInterrupted:
            # v0074：服务停机（DSM 停套件 / 升级 / 重启）——不是取消：状态回排队、
            # 进度与已采条目都留着，重启后 _load_jobs 会重新排队接着跑。
            logger.info(u"采集任务 %s 被停机打断，回队列等待重启续跑", job.job_id)
            job.set_status(STATUS_QUEUED)
            job.progress["stopped_by"] = "interrupted"
            job.progress["stopped_label"] = STOP_LABELS.get(u"interrupted", u"")
            job.progress["finished_epoch"] = None
            job.message = u"服务停止，已保留进度，重启后自动继续"
            job.updated_epoch = time.time()
            self._persist(job, force=True)
        except ApiError as exc:
            job.error_code = exc.code
            job.error_message = _one_line(exc.message)
            self._finish(job, STATUS_FAILED,
                         u"采集失败：%s" % _one_line(exc.message))
        except downloads.DownloadError as exc:
            job.error_code = exc.code
            job.error_message = _one_line(exc.message)
            self._finish(job, STATUS_FAILED,
                         u"采集失败：%s" % _one_line(exc.message))
        except Exception as exc:
            logger.exception(u"采集任务异常: %s", job.job_id)
            job.error_code = "CRAWL_FAILED"
            job.error_message = _one_line(u"%s" % exc)
            self._finish(job, STATUS_FAILED,
                         u"采集失败：%s" % _one_line(exc))
        finally:
            with self._lock:
                self._running.pop(job.job_id, None)
            self._persist(job, force=True)
            with self._lock:
                self._prune_locked()
            logger.info(u"采集任务 %s 结束: %s（%d 条）", job.job_id, job.status,
                        int(job.progress.get("items_found") or 0))

    # -- 对外接口（httpapi 直接按这些签名调）------------------------------
    def create(self, user, payload):
        """提交一个整站采集任务，回 ``{"job": snapshot}``。

        payload：``{"url": 站点或分类页地址, "scope": "site"|"category"（默认 site）,
        "categories": ["page_key",...] 或 null, "resolve": true（默认）,
        "max_pages": null|整数, "max_items": null|整数,
        "page_delay_min"/"page_delay_max": null|秒数（页与页之间，含分类之间那一跳）,
        "item_delay_min"/"item_delay_max": null|秒数（逐条取址时每条之间，
        ``resolve=false`` 时不生效）, "retry"/"play_retry": null|1–5}``。
        两个 ``max_*`` 不填就是 **不限**，只受安全阈值约束（防死循环）。
        节流与重试这 6 项（v0072）**夹到硬边界后随任务存下来**：填 999 页间隔就按
        60 秒跑，非数字 / 负数当没填（沿用全局），min>max 自动对调——界面上填错
        不该让任务起不来，所以这里一律不报 400。URL 复用下载中心的 SSRF 校验
        （``downloads.assert_url_allowed``，私网放行看 ``download_allow_private``）。
        """
        settings = self._settings_snapshot()
        if not isinstance(payload, dict):
            raise invalid(u"请求体必须是 JSON 对象")
        url = str(payload.get("url") or u"").strip()
        if not url:
            raise invalid(u"请提供站点地址")
        if len(url) > config.CRAWL_MAX_URL_LEN:
            raise invalid(u"地址过长（最多 %d 个字符）"
                          % config.CRAWL_MAX_URL_LEN)
        scope = str(payload.get("scope")
                    or config.CRAWL_SCOPE_DEFAULT).strip().lower()
        if scope not in config.CRAWL_SCOPES:
            raise invalid(u"scope 只能是 site / category")
        wanted = payload.get("categories")
        if wanted in (None, u"", [], {}):
            wanted = None
        elif isinstance(wanted, (list, tuple)):
            wanted = [str(item).strip() for item in wanted if str(item).strip()]
            wanted = wanted or None
        else:
            raise invalid(u"categories 需是分类标识列表或 null")
        max_pages = self._optional_int(payload.get("max_pages"), 1,
                                       config.CRAWL_SAFETY_MAX_PAGES,
                                       u"max_pages")
        max_items = self._optional_int(payload.get("max_items"), 1,
                                       config.CRAWL_SAFETY_MAX_ITEMS,
                                       u"max_items")
        pacing = normalize_pacing(payload)            # v0072：夹边界 + 对调，不报 400
        resolve_flag = payload.get("resolve")
        resolve = (bool(config.CRAWL_RESOLVE_DEFAULT)
                   if resolve_flag is None else bool(resolve_flag))
        try:
            downloads.assert_url_allowed(
                _encode_url(url), bool(settings.get("download_allow_private")))
        except downloads.DownloadError as exc:
            raise ApiError(exc.code, exc.message, details=exc.details)

        job = CrawlJob(make_job_id(), url, scope=scope, categories=wanted,
                       resolve=resolve, max_pages=max_pages,
                       max_items=max_items, user=user or u"", pacing=pacing)
        job.message = u"排队中"
        with self._lock:
            self._jobs[job.job_id] = job
            self._queue.append(job.job_id)
            self._persist(job, force=True)
            self._prune_locked()
        logger.info(u"新建采集任务 %s: %s（scope=%s resolve=%s%s）", job.job_id,
                    url, scope, resolve, _pacing_note(pacing))
        return {"job": job.snapshot()}

    def _optional_int(self, value, low, high, label):
        """可选整数：null / 空 = 不限（返回 None）；给了就必须落在范围内。"""
        if value in (None, u""):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise invalid(u"%s 需是整数或 null" % label)
        if number < low or number > high:
            raise invalid(u"%s 需在 %d–%d 之间或留空" % (label, low, high))
        return number

    def _stats_for(self, job):
        """列表行用的 ``{items, with_media, categories}``（v0077）。

        终态任务读随记录持久化的存量（``_finish`` 时算好）；排队 / 进行中 /
        还没存量的任务按**单个任务**现算并回填。这样列表不再对所有任务的条目
        做一次大 ``GROUP BY``（条目多时很慢，现场表现为「采集任务加载超时」），
        单次只扫一个任务自己的条目，毫秒级。
        """
        empty = {"items": 0, "with_media": 0, "categories": 0}
        stats = job.progress.get("stats")
        if job.status in FINAL_STATUSES and isinstance(stats, dict):
            return dict(stats)
        try:
            stats = self.store.crawl_job_stats(job.job_id)
        except Exception:
            logger.exception(u"采集任务统计查询失败: %s", job.job_id)
            if not isinstance(stats, dict):
                stats = dict(empty)
        if not isinstance(stats, dict):
            stats = dict(empty)
        job.progress["stats"] = dict(stats)
        return dict(stats)

    def list(self, user):
        """列任务（新的在前）+ 界面预填用的 ``defaults``。

        ``user`` 与其它接口保持一致，不按用户过滤。``defaults`` 与每条任务的
        ``stats`` 都是**新增键**，老前端忽略即可；搭在这里是为了不再新开路由
        （``/api/downloads/crawls/{job_id}`` 是通配，加一条就得抢在它前面注册，
        容易踩顺序）。``stats`` = 这个任务在库里的 ``{items, with_media,
        categories}``，任务行直接显示「采到多少条 / 多少个分类」。
        """
        del user
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda job: job.created_epoch or 0, reverse=True)
        rows = []
        for job in jobs:
            data = job.snapshot()
            data["stats"] = self._stats_for(job)
            rows.append(data)
        return {"jobs": rows, "defaults": self.defaults()}

    def detail(self, user, job_id):
        """单个任务的进度（带 steps 与分类计划，界面轮询就用它）。

        载荷那 6 个字段在这里回的是**这个任务真正会用的值**（任务自带 > settings >
        config）：界面要看得见「这一趟到底隔多久、重试几次」，而不是一串 null。
        """
        job = self._get(job_id)
        data = job.snapshot(include_detail=True)
        data.update(self._job_pacing_view(job))
        return {"job": data}

    def items(self, user, job_id, page=1, page_size=50,
                category_key=None):
        """分页读已入库的条目（按入库顺序 ``seq``）。

        ``category_key`` 可选：只列某个分类的条目（界面按分类翻页就用它）。回 ``{"items", "total", "page", "page_size"}``——``total`` 是过滤后的总数，界面靠它翻页。
        """
        del user
        self._get(job_id)
        try:
            page = int(page or 1)
        except (TypeError, ValueError):
            raise invalid(u"page 需是整数")
        if page < 1:
            raise invalid(u"page 需从 1 开始")
        try:
            page_size = int(page_size or config.CRAWL_ITEMS_PAGE_SIZE_DEFAULT)
        except (TypeError, ValueError):
            raise invalid(u"page_size 需是整数")
        if page_size < 1 or page_size > config.CRAWL_ITEMS_PAGE_SIZE_MAX:
            raise invalid(u"page_size 需在 1–%d 之间"
                          % config.CRAWL_ITEMS_PAGE_SIZE_MAX)
        key = str(category_key).strip() if category_key else None
        total = self.store.count_crawl_items(job_id, category_key=key)
        rows = self.store.list_crawl_items(
            job_id, category_key=key, offset=(page - 1) * page_size,
            limit=page_size)
        return {"items": rows, "total": total, "page": page,
                "page_size": page_size}

    # v0074：分类清单（界面要看得见「每个分类采到多少条」，也要能照着分类下手）
    def categories(self, user, job_id):
        """这个任务采到的分类与各分类条数（下载页的两个弹窗都靠它）。

        **数的是库里的条目**，不是前端翻出来的：以前界面只能一页页读条目自己数，
        翻到上限就截断，真站几十个分类根本数不全。这里直接一条 ``GROUP BY`` 出全量。

        排序照采集顺序（库里 ``first_seq``）；任务还在跑的时候，把「已发现但还没
        采到条目」的分类也列出来（``harvested=false``、``total=0``），这样能看到
        「42 类里采到 17 类」的进度，也不会以为漏了分类。计划里的 key 与条目里的
        ``category_key`` 是同一个值（都来自分类落地页的 ``page_key``）。

        同名分类很常见（实测 42 类里有 2 个重名）：``label`` 在重名时把 key 的末尾
        那段带上去，界面显示 ``label``、提交仍用 ``category_key``。
        """
        job = self._get(job_id)
        groups = self.store.crawl_item_groups(job_id) or []
        by_key = {}
        for group in groups:
            key = str(group.get("category_key") or u"")
            if key:
                by_key[key] = group
        rows = []
        for category in (job.progress.get("categories") or []):
            if not isinstance(category, dict):
                continue
            key = str(category.get("page_key") or u"")
            if not key:
                continue
            group = by_key.pop(key, None)
            if group is not None:
                rows.append(self._category_row(key, group))
            else:
                # 计划里有、库里还没条目：正在采 / 还没轮到，照样列出来（0 条）
                name = str(category.get("name") or key)
                rows.append({
                    "category_key": key,
                    "category_name": name,
                    "label": name,
                    "total": 0, "with_media": 0, "failed": 0,
                    "first_seq": 0, "harvested": False})
        # 计划外的分类（站点改版、条目是别的入口采到的）不能吞掉，接在后面
        for key in sorted(by_key):
            group = by_key.get(key)
            if group:
                rows.append(self._category_row(key, group))
        self._label_categories(rows)
        totals = {"categories": len(rows), "harvested": 0, "items": 0,
                  "with_media": 0, "failed": 0}
        for row in rows:
            if row["total"]:
                totals["harvested"] += 1
            totals["items"] += row["total"]
            totals["with_media"] += row["with_media"]
            totals["failed"] += row["failed"]
        return {"job_id": job_id, "categories": rows, "totals": totals}

    @staticmethod
    def _category_row(key, group):
        """库里的分类汇总 → 界面行（字段一次给全，界面不用判缺键）。"""
        def _int(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0
        return {
            "category_key": key,
            "category_name": str(group.get("category_name") or key),
            "label": str(group.get("category_name") or key),
            "total": _int(group.get("total")),
            "with_media": _int(group.get("with_media")),
            "failed": _int(group.get("failed")),
            "first_seq": _int(group.get("first_seq")),
            "harvested": _int(group.get("total")) > 0,
        }

    @staticmethod
    def _label_categories(rows):
        """重名分类的 ``label`` 带上 key 末尾那段（只有 key 能区分这两个分类）。"""
        counts = {}
        for row in rows:
            name = row["category_name"]
            counts[name] = counts.get(name, 0) + 1
        for row in rows:
            label = row["category_name"]
            if counts.get(label, 0) > 1:
                tail = str(row["category_key"]).split("/")[-1].split("?")[0]
                if tail:
                    label = u"%s（%s）" % (label, tail)
            row["label"] = label

    def cancel(self, user, job_id):
        """取消：排队中的直接出队，在跑的下一个检查点退出；**已采到的条目保留**。"""
        del user
        job = self._get(job_id)
        if job.finished:
            raise ApiError("CRAWL_FINISHED", u"任务已结束，无法取消")
        job.request_cancel()
        if job.status == STATUS_QUEUED:
            with self._lock:
                if job_id in self._queue:
                    self._queue.remove(job_id)
            job.progress["stopped_by"] = "cancelled"
            self._finish(job, STATUS_CANCELLED, u"已取消")
        else:
            # 在跑的任务：下一个检查点才真退出去，这段时间界面显示「取消中」。
            # 作业状态机不变（还是 running），只有对外进度多一个过渡值。
            job.message = u"正在取消…"
            job.progress["status"] = "cancelling"
            self._touch(job, force=True)
        return {"job": job.snapshot()}

    def pause(self, user, job_id):
        """暂停采集（v0075）：排队中的直接停住，在跑的下一个检查点退出。

        已采条目与进度都留着；重启后**保持暂停**（不会自动接着跑）。
        """
        job = self._get(job_id)
        if job.finished:
            raise ApiError("CRAWL_FINISHED", u"任务已结束，无法暂停")
        if job.status == STATUS_PAUSED:
            return {"job": job.snapshot()}
        if job.status == STATUS_QUEUED:
            # 还没起跑：直接停住，不出队也不起线程
            with self._lock:
                if job_id in self._queue:
                    self._queue.remove(job_id)
            job.set_status(STATUS_PAUSED)
            job.request_pause()
            job.progress["stopped_by"] = u"paused"
            job.progress["stopped_label"] = u"已暂停"
            job.message = u"已暂停，进度已保留"
            job.updated_epoch = time.time()
            self._persist(job, force=True)
            return {"job": job.snapshot()}
        job.request_pause()
        job.message = u"正在暂停…"
        job.progress["status"] = u"pausing"
        self._touch(job, force=True)
        return {"job": job.snapshot()}

    def resume(self, user, job_id):
        """继续采集（v0075）：回 ``queued`` 重新排队，从断点那一页接着翻。"""
        job = self._get(job_id)
        if job.status != STATUS_PAUSED:
            raise ApiError("CRAWL_NOT_PAUSED",
                           u"只有已暂停的任务能继续（当前状态：%s）"
                           % STATUS_LABELS.get(job.status, job.status))
        job.clear_pause()
        job.set_status(STATUS_QUEUED)
        job.progress["stopped_by"] = u""
        job.progress["stopped_label"] = u""
        job.progress["finished_epoch"] = None
        job.message = u"继续采集"
        job.updated_epoch = time.time()
        with self._lock:
            if job_id not in self._queue:
                self._queue.append(job_id)
        self._persist(job, force=True)
        return {"job": job.snapshot()}

    def delete(self, user, job_id):
        """删除采集任务，**连同已采的条目一起删**（v0075）。

        在跑的 / 排队的也能删：先取消（排队中的直接出队），再打 ``deleted``
        标记把落库通道关掉，最后从内存与库里一起清掉。标记是为了兜住一个竞态：
        采集线程要到下一个检查点才退出，它收尾时的 ``_persist`` / ``_finish``
        看到 ``deleted`` 就不再写库，否则删完的任务会被写回去「复活」。

        已下载的内容不在这里管——那是下载组的事（``downloads.purge_group``）。
        """
        job = self._get(job_id)
        was_active = not job.finished
        if was_active:
            job.clear_pause()
            job.request_cancel()
            job.progress["stopped_by"] = "cancelled"
            if job.status == STATUS_QUEUED and job_id in self._queue:
                with self._lock:
                    if job_id in self._queue:
                        self._queue.remove(job_id)
        job.deleted = True
        with self._lock:
            self._jobs.pop(job_id, None)
        try:
            self.store.delete_crawl_job(job_id)
        except Exception:
            logger.exception(u"删除采集任务失败: %s", job_id)
            raise ApiError("CRAWL_DELETE_FAILED", u"删除采集任务失败，请重试")
        try:
            self.store.audit("crawl_delete", user or u"",
                             {"job_id": job_id, "cancelled": bool(was_active)})
        except Exception:
            logger.exception(u"写审计失败: %s", job_id)
        return {"ok": True, "deleted": job_id, "cancelled": bool(was_active)}

    def import_groups(self, user, job_id, payload):
        """把采到的条目按分类交给 ``DownloadService.create()``，一个分类一个下载组。

        payload：``{"category_keys": [...] 或 null（null = 所有有可用地址的分类）,
        "group_prefix": "", "serial": true}``。组名 = 前缀 + 分类名；一个分类的条目
        超过一批的上限（``config.DOWNLOAD_BATCH_MAX_ITEMS`` = 200）时拆成多组、组名
        带「(第N批)」。没有可用媒体地址的分类跳过，并在 ``skipped`` 里说明原因。

        真实 ``DownloadService.create`` 的入参形状（实测源码）：
        ``{"title": 组名, "group_title": 组名, "urls": [媒体地址...], "serial": 布尔,
        "titles": {媒体地址: 条目名}, "options": {可选}}``；回参里组信息在
        ``result["group"]``（``group_id`` / ``title`` / ``url_count``）。
        媒体地址**跨域照原样交**（防盗链由 referer / cookie 设置兜）。
        """
        job = self._get(job_id)
        payload = payload if isinstance(payload, dict) else {}
        keys = payload.get("category_keys")
        if keys in (None, u"", [], {}):
            keys = None
        elif isinstance(keys, (list, tuple)):
            keys = [str(item).strip() for item in keys if str(item).strip()]
            keys = keys or None
        else:
            raise invalid(u"category_keys 需是分类标识列表或 null")
        prefix = str(payload.get("group_prefix") or u"").strip()
        if len(prefix) > config.CRAWL_GROUP_PREFIX_MAX:
            raise invalid(u"group_prefix 最长 %d 个字符"
                          % config.CRAWL_GROUP_PREFIX_MAX)
        serial_flag = payload.get("serial")
        serial = True if serial_flag is None else bool(serial_flag)
        if self._downloads is None:
            raise ApiError("CRAWL_NO_DOWNLOAD_SERVICE",
                           u"下载服务未就绪，无法导入下载组")

        groups = self.store.crawl_item_groups(job_id)
        if keys is not None:
            known = {}
            for group in groups:
                known[str(group.get("category_key"))] = group
            picked = []
            for key in keys:
                if key in known:
                    picked.append(known[key])
                else:
                    picked.append({"category_key": key, "category_name": key,
                                   "total": 0, "with_media": 0})
            groups = picked
        created = []
        skipped = []
        batch_limit = max(1, int(config.DOWNLOAD_BATCH_MAX_ITEMS))
        for group in groups:
            key = str(group.get("category_key") or u"")
            name = str(group.get("category_name") or key)
            total = int(group.get("total") or 0)
            if not int(group.get("with_media") or 0):
                skipped.append({"category_key": key, "category_name": name,
                                "reason": u"没有可用的媒体地址（共 %d 条）"
                                          % total})
                continue
            rows = self.store.list_crawl_items(
                job_id, category_key=key,
                limit=config.CRAWL_SAFETY_MAX_ITEMS)
            urls = []
            titles = {}
            for row in rows:
                media_url = str(row.get("media_url") or u"")
                if not media_url or media_url in titles:
                    continue                # 没地址的条目不进下载组；同地址只留一条
                urls.append(media_url)      # 跨域媒体地址照原样交，不做同域过滤
                title = str(row.get("title") or u"").strip()
                titles[media_url] = title
            if not urls:
                skipped.append({"category_key": key, "category_name": name,
                                "reason": u"没有可用的媒体地址"})
                continue
            chunks = [urls[start:start + batch_limit]
                      for start in range(0, len(urls), batch_limit)]
            for position, chunk in enumerate(chunks, 1):
                title = u"%s%s" % (prefix, name)
                if len(chunks) > 1:
                    title = u"%s (第%d批)" % (title, position)
                try:
                    result = self._downloads.create(user, {
                        "title": title,
                        "group_title": title,
                        "urls": chunk,
                        "serial": serial,
                        "titles": dict((url, titles.get(url) or url)
                                      for url in chunk),
                        # v0075：这个组是哪次采集的哪个分类导进来的——
                        # 界面靠它显示来源，也靠它「删掉这个分类下载的内容」
                        "source": {"crawl_job_id": job_id,
                                   "category_key": key,
                                   "category_name": name},
                    }) or {}
                except ApiError as exc:
                    skipped.append({"category_key": key, "category_name": name,
                                    "reason": u"%s: %s" % (exc.code, _one_line(
                                        exc.message))})
                    continue
                record = result.get("group") or {}
                created.append({
                    "group_id": record.get("group_id"),
                    "group_title": record.get("title") or title,
                    "url_count": int(record.get("url_count") or len(chunk)),
                })
        self._step(job, "import", "done",
                   u"导入 %d 个下载组，跳过 %d 个分类"
                   % (len(created), len(skipped)))
        return {"groups": created, "skipped": skipped}

    # -- 杂项 ----------------------------------------------------------
    def _get(self, job_id):
        """按 id 取任务（内存里没有就从库里重建，重建后放进缓存）。"""
        if not job_id:
            raise not_found(u"采集任务不存在")
        with self._lock:
            job = self._jobs.get(job_id)
        if job is not None:
            return job
        record = self.store.load_crawl_job(job_id)
        if record is None:
            raise not_found(u"采集任务不存在")
        job = CrawlJob.from_record(record)
        with self._lock:
            return self._jobs.setdefault(job.job_id, job)

    def counts(self):
        result = dict((status, 0) for status in STATUSES)
        with self._lock:
            for job in self._jobs.values():
                result[job.status] = result.get(job.status, 0) + 1
        return result

    def queue_snapshot(self):
        """调度台用：正在跑 / 排队中的任务（整站串行，所以并发恒为 1）。"""
        with self._lock:
            running = [job for job in self._jobs.values()
                       if job.status == STATUS_RUNNING]
            queued = [job for job in self._jobs.values()
                      if job.status == STATUS_QUEUED]
        running.sort(key=lambda job: job.started_epoch or 0)
        queued.sort(key=lambda job: job.created_epoch or 0)
        return {"running": [job.snapshot() for job in running],
                "queued": [job.snapshot() for job in queued],
                "counts": self.counts(),
                "concurrency": 1}
