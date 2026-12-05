# -*- coding: utf-8 -*-
"""苹果CMS / MacCMS 页面解析（v0070 / v0071，docs/DOWNLOAD_CONTRACT.md §19）。

纯字符串处理：**不发网络请求、不读写文件、不执行 JavaScript**。
输入「页面 HTML + 该页地址」，输出条目列表 / 当前分类名 / 下一页地址 /
分类导航 / 入口跳转候选 / 播放页候选；播放页里的媒体地址由 `resolve_media`
复用 `pageparse` 提取。抓取与翻页编排在 `downloads.DownloadService`。

页面形态全部**从当前页自己的链接结构里学**，代码里不写死站点专有路径词：
分类页、条目详情、播放页、分页都是 ``/<目录>/<数字id>[-…].html`` 这一族地址，
其中分类页与条目页的**目录段不同**（当前页所在目录就是分类目录，它下面的
数字链接是同级分类页不是条目），播放页比详情地址多两段「集-话」后缀
（实测 ``/<另一个目录>/<id>-1-1.html``，即第 1 集第 1 话那一版）。

列表页条目形态（已实测抓取确认，标题是十进制数字字符实体）::

    <a name="rdmonclick" href="/detail/215244.html" target="_blank"
       class="video-unit">
      <div class="video-unit__pic objectfit">
        <img src="/static/img/lazy.svg" data-src="/static/img/1.png" />
      </div>
      <div class="video-unit__caption">&#12304;…&#12305;示例编号</div>
    </a>

站点根地址是一 KB 出头的**入口壳**：整页一个分类链接都没有，真入口只写在
内联 JS 的字符串数组里（跳转时还要拼上问号参数），跟着它落地才是上面那种
列表页（实测三个入口都落在同一个 host，不发生跨域跳转）。入口路径是中文，
**本模块只返回解码后的原始路径**，要发请求的一方自己 percent-encode
（`urllib.parse.quote`），这里绝不碰编码。
页面里布满广告外链（停放域名、广告域名，域名五花八门），所以凡是跟当前页
不同 host 的链接一律跳过并计数（`filter_same_host`）。

约定：所有对外函数**都不抛异常**，解析不到就返回空列表 / 空串 / None，
由调用方决定是报错还是继续（翻页的停止条件只看「本页 0 条目」与「本页全是
已见过的条目」，绝不相信页面里的分页导航页码——实测这类站点导航只标 1–5，
实际有 11 页以上，且不存在的页也回 HTTP 200 但 0 个条目）。
"""

from __future__ import absolute_import

import html as html_module
import logging
import re
import urllib.parse

from . import pageparse

logger = logging.getLogger("dupcleaner.catalog")

# 条目锚点：<a ... class="video-unit" ...>。模板可能改名或加额外 class，
# 因此只要求 class 值里出现独立的 video-unit —— 下划线也算单词字符，
# 所以 \bvideo-unit\b **不会**命中 video-unit__pic / video-unit__caption。
_ANCHOR_RE = re.compile(r"<\s*a\b([^>]*)>", re.IGNORECASE)
_UNIT_CLASS_RE = re.compile(r"\bvideo-unit\b", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""(?P<name>[A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s"'>]+)""")

# 条目地址的形态：与当前页同域、路径末段是 ``/<目录>/<纯数字>.html``、
# 目录又不是当前分类页自己的目录（没有 video-unit 容器时按这条认）。
_EXT_TAIL_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")
_DIGIT_STEM_RE = re.compile(r"^\d+(?:-\d+)*$")
# 同一目录至少要两条同形态链接才算条目目录：单条零散链接多半是导航/广告。
_MIN_ITEM_LINKS_PER_DIR = 2

# 标题块：video-unit__caption 里的文本（标签名不固定，逐个都试一遍）
_CAPTION_RE = re.compile(
    r"""class\s*=\s*["'][^"']*\bvideo-unit__caption\b[^"']*["'][^>]*>"""
    r"""(.*?)</\s*(?:div|span|p|h2|h3|h4|a)\s*>""",
    re.IGNORECASE | re.DOTALL)
# 兜底标题：条目里没有 caption 块时看整段锚点内容
_ALT_RE = re.compile(r"""\balt\s*=\s*["']([^"']*)["']""", re.IGNORECASE)

# 封面：懒加载站点把真地址放 data-src，src 只是占位图
_COVER_RE = re.compile(
    r"""\b(?:data-src|data-original|data-lazy-src|data-echo)\s*=\s*"""
    r"""["']([^"']*)["']""", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""\b(?:data-src|data-original|src)\s*=\s*"""
                         r"""["']([^"']*)["']""", re.IGNORECASE)

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")

# 播放地址：详情地址换目录 + 「集-话」后缀（实测默认那一版是 -1-1）。
# 「详情 → 播放」在这类模板里只是目录名最后一个词不同（detail / play 这一对
# 通用词），站点专有的前缀照页面学到的原样保留，所以只换词尾、不写死路径。
_EPISODE_SUFFIX = u"-1-1"
_PLAY_TAIL_WORDS = ((u"detail", u"play"),)

# 分类名来源：<h1> → <title> → 面包屑
_H1_RE = re.compile(r"<\s*h1\b[^>]*>(.*?)</\s*h1\s*>",
                    re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<\s*title\b[^>]*>(.*?)</\s*title\s*>",
                       re.IGNORECASE | re.DOTALL)
_BREADCRUMB_RE = re.compile(
    r"""<\s*(?:div|nav|ol|ul|section|header|span)\b[^>]*"""
    r"""class\s*=\s*["'][^"']*breadcrumb[^"']*["'][^>]*>(.*?)"""
    r"""</\s*(?:div|nav|ol|ul|section|header|span)\s*>""",
    re.IGNORECASE | re.DOTALL)
# 面包屑里要丢掉的导航词（不是分类名）
_BREADCRUMB_NOISE = frozenset((
    u"首页", u"主页", u"最新", u"分类", u"更多", u"下一页", u"上一页",
    u"尾页", u"正文", u"当前位置", u"您现在的位置", u"home", u"index",
    u"category", u"vod", u"video",
))
# `<h1>` / `<title>` 尾部常挂站名（「示例分类 - 某某影视」），先切掉再清洗
_TITLE_SEP_RE = re.compile(u"[_|｜丨]+|\\s*[-–—]\\s+|\\s+[-–—]\\s*")
_SITE_HINT_RE = re.compile(
    u"(?:网|站|视频|影视|影院|映画|电影|频道|专区|资源|大全|在线|APP|app)$")

# 分页：/list/71.html → /list/71-2.html → /list/71-3.html
_HTML_SUFFIX = u".html"
_PAGED_STEM_RE = re.compile(r"^(?P<prefix>.+)-(?P<page>\d+)$", re.DOTALL)

# resolve_media 采纳的候选类型（pageparse 把直链叫 file，这里兼容 direct）
_MEDIA_KINDS = (u"hls", u"dash", u"direct", u"file")

_MAX_TITLE_CHARS = 200
_MAX_CATEGORY_CHARS = 80


# ----------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------
def _attrs(text):
    """把一段标签属性解析成 {小写属性名: 值}（同名取第一个）。"""
    out = {}
    for match in _ATTR_RE.finditer(text or u""):
        value = match.group("value") or u""
        if len(value) >= 2 and value[0] == value[-1] and value[0] in (u'"',
                                                                      u"'"):
            value = value[1:-1]
        out.setdefault(match.group("name").lower(), value)
    return out


def _plain_text(fragment):
    """实体还原 → 去标签 → 折叠空白（不解码出来的标签，先按原文处理）。"""
    raw = fragment or u""
    try:
        raw = html_module.unescape(raw)
    except Exception:  # pragma: no cover - 兜底
        pass
    raw = _TAG_RE.sub(u" ", raw)
    return _SPACE_RE.sub(u" ", raw).strip()


def _absolute(value, base_url):
    """把 href / data-src 补成绝对地址；data: 占位图之类直接丢掉。"""
    text = _SPACE_RE.sub(u"", (value or u"").strip())
    if not text:
        return u""
    lower = text.lower()
    if lower.startswith(("data:", "javascript:", "blob:", "about:", "mailto:")):
        return u""
    if lower.startswith("//"):
        scheme = u"http:" if _scheme_of(base_url) == u"http" else u"https:"
        return scheme + text
    if not (base_url or u""):
        return text if _scheme_of(text) in (u"http", u"https") else u""
    try:
        return urllib.parse.urljoin(base_url, text)
    except ValueError:
        return u""


def _scheme_of(url):
    """地址的协议（小写）；判不出返回空串（不写 ``xxx://`` 这种字面量）。"""
    try:
        return (urllib.parse.urlsplit(url or u"").scheme or u"").lower()
    except ValueError:
        return u""


def _path_of(url):
    """地址的路径部分；判不出返回空串。"""
    try:
        return urllib.parse.urlsplit(url or u"").path or u""
    except ValueError:
        return u""


def _path_dir(path):
    """``/list/71-2.html`` → ``/list``；根下返回 ``/``，没有斜杠返回空串。"""
    text = _path_of(path)
    if u"/" not in text:
        return u""
    return text.rsplit(u"/", 1)[0] or u"/"


def _path_name(path):
    """路径末段：``/list/71-2.html`` → ``71-2.html``。"""
    return _path_of(path).rsplit(u"/", 1)[-1]


def _numeric_segments(url_or_path):
    """把路径末段拆成数字段：``/list/71-2.html`` → ``["71", "2"]``。

    末段不是「数字[-数字…]（带不带扩展名都行）」就返回 None。实测这一族地址
    分别当分类页（``/<目录>/<数字>.html``）、条目详情（``/<目录>/<id>.html``）、
    播放页（``/<目录>/<id>-集-话.html``，末两段是「集-话」）、分页
    （``/<目录>/<数字>-2.html``），目录名只是碰巧带站点专有的前缀。
    """
    stem = _EXT_TAIL_RE.sub(u"", _path_name(url_or_path))
    if not stem or not _DIGIT_STEM_RE.match(stem):
        return None
    return stem.split(u"-")


def _page_suffix_in_path(path):
    """末段带不带「-N」分页后缀（``71-2.html`` 是，``71.html`` 不是）。"""
    return bool(_PAGE_SUFFIX_RE.search(_path_name(path)))


# ----------------------------------------------------------------------
# 同域判定（广告外链满页飞，异域的链接一律不跟）
# ----------------------------------------------------------------------
_DEFAULT_PORTS = {u"http": 80, u"https": 443}


def _idna_host(host):
    """把 Unicode / punycode 主机名归一成同一种 ASCII 写法，转不动就原样返回。"""
    if host.startswith(u"["):                     # IPv6 字面量
        return host
    try:
        return host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):  # pragma: no cover - 空标签之类怪值
        return host


def _host_key(url, base_url=u""):
    """把地址归一成能直接比较的 ``(host, port)``；判不出返回 None。

    大小写无关；默认端口（http=80 / https=443）写成显式数字也算同一个；host
    先做 punycode 归一（Unicode 写法与 ``xn--`` 写法来回归一）。协议不参与
    比较，但两种地址都必须是 http / https 能请求的绝对地址。
    """
    absolute = _absolute(url, base_url)
    if not absolute:
        return None
    try:
        parsed = urllib.parse.urlsplit(absolute)
        scheme = (parsed.scheme or u"").lower()
        host = (parsed.hostname or u"").lower()
        port = parsed.port
    except ValueError:
        return None
    if scheme not in (u"http", u"https") or not host:
        return None
    if port == _DEFAULT_PORTS.get(scheme):
        port = None
    return (_idna_host(host), port)


def same_host(link_url, base_url):
    """``link_url`` 与 ``base_url`` 是否同一个 host。

    忽略大小写；默认端口（http=80 / https=443）写出来也算同；host 先做
    punycode 归一，两种写法来回一致；**只有完全相同的 host 才算同域，不做
    子域 / 父域包含**（``www.a.test`` 对 ``a.test`` 算外部）。相对地址先按
    ``base_url`` 补全再比；任一地址补不成带 host 的可请求绝对地址就返回
    False（协议只认 http / https，协议本身不参与比较）。
    """
    left = _host_key(link_url, base_url)
    if left is None:
        return False
    right = _host_key(base_url, base_url)
    if right is None:
        return False
    return left == right


def filter_same_host(urls, base_url):
    """``(kept, skipped)``：过滤掉与 ``base_url`` 不同 host 的地址。

    ``kept`` 是按输入顺序去重后的**绝对地址**列表（相对地址先按 ``base_url``
    解析）；``skipped`` 是被丢掉的条数（异域地址，以及 ``javascript:`` / 空
    href 之类补不成绝对地址的）。**重复地址只保留第一条，不计进 skipped**，
    所以 ``len(kept) + skipped`` 可能小于输入条数。
    ``base_url`` 为空时谁都无法证明同域，全部丢掉。
    """
    try:
        return _filter_same_host(urls, base_url or u"")
    except Exception:  # pragma: no cover - 解析层绝不抛异常
        logger.debug(u"同域过滤失败", exc_info=True)
        return [], 0


def _filter_same_host(urls, base_url):
    if urls is None:
        return [], 0
    if isinstance(urls, str):
        urls = [urls]
    kept = []
    seen = set()
    skipped = 0
    for raw in urls:
        absolute = _absolute(raw, base_url)
        if not absolute or not same_host(absolute, base_url):
            skipped += 1
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        kept.append(absolute)
    return kept, skipped


def _item_id_of(href):
    """条目 ID：路径末段最前面那串数字（``/<目录>/215244-1-1.html`` → 215244）。

    详情、播放、分页地址都把条目号写在末段最前面，所以取第一段数字就是条目号；
    末段混了别的文字时退回「末段里出现的第一串数字」。
    """
    segments = _numeric_segments(href)
    if segments:
        return segments[0]
    numbers = re.findall(r"\d+", _path_name(href))
    return numbers[0] if numbers else u""


# ----------------------------------------------------------------------
# 从页面链接里学目录分工（分类目录 / 条目目录 / 播放目录）
# ----------------------------------------------------------------------
def _numbered_links(page_html, page_url):
    """扫一遍锚点，产出同域编号地址：``(目录, 是否分页, 绝对地址, 锚文本)``。

    只收「/<目录>/<数字>[-N].html」这一族形态，并按当前页地址剔掉异域链接。
    """
    out = []
    for match in _NAV_ANCHOR_RE.finditer(page_html or u""):
        href = (match.group("href") or u"").strip()
        if not href:
            continue
        absolute = _absolute(href, page_url)
        if not absolute or not same_host(absolute, page_url):
            continue
        path = _path_of(absolute)
        if not _numeric_segments(path):
            continue
        out.append((_path_dir(path), _page_suffix_in_path(path), absolute,
                    match.group("text")))
    return out


def _tally_dirs(links, want_paged):
    """按目录统计编号链接条数，返回目录列表（条数多的在前，同数按出现顺序）。"""
    counts = {}
    order = []
    for directory, paged, _url, _text in links:
        if paged != want_paged or not directory:
            continue
        if directory not in counts:
            counts[directory] = 0
            order.append(directory)
        counts[directory] += 1
    return sorted(order, key=lambda item: -counts[item])


def _list_dirs(links, page_url):
    """列表目录：当前页自己的目录 + 出现过分页链接（末段带 -N）的目录。

    只有分类列表页才有分页条，所以带分页后缀的目录一定是列表目录；列表目录里
    的编号链接是同级分类页，不是条目（实测条目在另一个目录下）。
    """
    dirs = []
    own = _path_dir(_path_of(page_url))
    if own:
        dirs.append(own)
    for directory in _tally_dirs(links, True):
        if directory not in dirs:
            dirs.append(directory)
    return dirs


def _learn_category_dir(links, page_url):
    """分类目录：当前页目录最可信，其次有分页条的目录，其次编号链接最多的目录。"""
    own = _path_dir(_path_of(page_url))
    if own and any(item[0] == own and not item[1] for item in links):
        return own
    for order in (_tally_dirs(links, True), _tally_dirs(links, False)):
        for directory in order:
            if directory and directory != own:
                return directory
    return own


def _learn_play_dir(links):
    """页面上「集-话」地址（末三段都是数字）所在目录；没有返回空串。"""
    counts = {}
    order = []
    for directory, _paged, _url, _text in links:
        if not directory or len(_numeric_segments(_url) or []) < 3:
            continue
        if directory not in counts:
            counts[directory] = 0
            order.append(directory)
        counts[directory] += 1
    best = u""
    for directory in order:
        if not best or counts[directory] > counts[best]:
            best = directory
    return best


def _play_dir_of(detail_url, learned):
    """详情地址所在目录 → 播放页目录：页面学到的优先，否则换目录名的词尾。"""
    if learned:
        return learned
    directory = _path_dir(_path_of(detail_url))
    lowered = directory.lower()
    for source, target in _PLAY_TAIL_WORDS:
        if lowered.endswith(source):
            return directory[:len(directory) - len(source)] + target
    return directory


# ----------------------------------------------------------------------
# 条目列表
# ----------------------------------------------------------------------
def _candidate_anchors(text):
    """扫一遍锚点，产出候选条目（先记录原文片段，过滤分两轮做）。"""
    lowered = text.lower()
    found = []
    for match in _ANCHOR_RE.finditer(text):
        attrs = _attrs(match.group(1))
        href = (attrs.get("href") or u"").strip()
        if not href:
            continue
        ends = lowered.find(u"</a>", match.end())
        inner = text[match.end():ends] if ends > match.end() else u""
        item_id = _item_id_of(href)
        if not item_id:
            continue
        found.append({
            "unit": bool(_UNIT_CLASS_RE.search(attrs.get("class") or u"")),
            "href": href,
            "item_id": item_id,
            "inner": inner,
        })
    return found


def _caption_title(candidate):
    """页面上自带的标题：caption 块 → img alt；都没有就回空。

    回空意味着这条链接在页面上**没有可读名字**（多半是友链、公告、广告这类
    零散链接），调用方据此判断它不像列表条目。
    """
    inner = candidate.get("inner") or u""
    for pattern in (_CAPTION_RE, _ALT_RE):
        for match in pattern.finditer(inner):
            title = pageparse.clean_title(_plain_text(match.group(1)))
            if title:
                return title[:_MAX_TITLE_CHARS]
    return u""


def _title_of(candidate):
    """条目标题：页面自带标题 → 「ID <条目号>」兜底。"""
    title = _caption_title(candidate)
    if title:
        return title
    item_id = candidate.get("item_id") or u""
    return (u"ID %s" % item_id) if item_id else u""


def _cover_of(candidate):
    """封面：懒加载真地址（data-src 系列），没有就退回 img src。"""
    inner = candidate.get("inner") or u""
    for pattern in (_COVER_RE, _IMG_SRC_RE):
        for match in pattern.finditer(inner):
            value = (match.group(1) or u"").strip()
            if value:
                return value
    return u""


def extract_items(page_html, page_url=u""):
    """列表页 HTML → 条目列表（按页面出现顺序、按 item_id 去重）。

    返回 ``[{"item_id", "title", "detail_url", "play_url", "cover_url"}]``；
    解析不到返回空列表，任何异常都不抛出。
    """
    try:
        return _extract_items(page_html or u"", page_url or u"")
    except Exception:  # pragma: no cover - 解析层绝不让上层崩
        logger.debug(u"列表页条目解析失败", exc_info=True)
        return []


def _fallback_item_dirs(found, page_url, skip_dirs):
    """没有 video-unit 容器时从链接里学「条目目录」。

    判定：与当前页同域、末段是 ``/<目录>/<纯数字>.html``、目录既不是当前页
    自己的目录也不是学出来的列表目录；同一目录至少 `_MIN_ITEM_LINKS_PER_DIR`
    条才算数（单条零散链接多半是导航或广告，实测一页几十个条目不会漏）。

    还要这个目录里**至少有一条链接在页面上自带真标题**：真正的列表卡片一定带
    标题，而翻到末页之后站点回的残页里往往只剩友链 / 公告那类零散链接——它们
    也长得像「某目录下的数字页」，但页面上一个名字都没有，收进来只会变成一串
    没有标题的假条目，还会让翻页多跑好几页才靠重复收尾。
    """
    counts = {}
    captioned = {}
    order = []
    for candidate in found:
        absolute = _absolute(candidate["href"], page_url)
        if not absolute or not same_host(absolute, page_url):
            continue
        path = _path_of(absolute)
        segments = _numeric_segments(path)
        if not segments or len(segments) > 1 or _page_suffix_in_path(path):
            continue
        directory = _path_dir(path)
        if not directory or directory in skip_dirs:
            continue
        if directory not in counts:
            counts[directory] = 0
            captioned[directory] = 0
            order.append(directory)
        counts[directory] += 1
        if _caption_title(candidate):
            captioned[directory] += 1
    return set(item for item in order
               if counts[item] >= _MIN_ITEM_LINKS_PER_DIR
               and captioned[item] >= 1)


def _extract_items(page_html, page_url):
    text = page_html or u""
    if not text.strip():
        return []
    found = _candidate_anchors(text)
    if not found:
        return []
    links = _numbered_links(text, page_url)
    # 正常模板靠 class="video-unit" 认条目；模板改名了退而求其次，按「同域 +
    # 末段是 /<目录>/<纯数字>.html + 该目录不是列表目录」认（条目页和分类页的
    # 目录段不同，这两个目录都是从当前页自己的链接结构里学出来的）。
    unit_items = [item for item in found if item["unit"]]
    picked = unit_items
    if not picked:
        item_dirs = _fallback_item_dirs(found, page_url,
                                        _list_dirs(links, page_url))
        picked = [item for item in found
                  if _path_dir(_path_of(_absolute(item["href"],
                                                  page_url))) in item_dirs]
    if not picked:
        return []
    play_dir = _learn_play_dir(links)
    result = []
    seen = set()
    for candidate in picked:
        item_id = candidate["item_id"]
        if item_id in seen:
            continue
        seen.add(item_id)
        href = candidate["href"]
        detail_url = _absolute(href, page_url) or href
        play_path = u"%s/%s%s%s" % (
            _play_dir_of(detail_url, play_dir), item_id, _EPISODE_SUFFIX,
            _HTML_SUFFIX)
        result.append({
            "item_id": item_id,
            "title": _title_of(candidate),
            "detail_url": detail_url,
            "play_url": _absolute(play_path, page_url) or play_path,
            "cover_url": _absolute(_cover_of(candidate), page_url),
        })
    return result


# ----------------------------------------------------------------------
# 当前分类名
# ----------------------------------------------------------------------
def _breadcrumb_tokens(block):
    """面包屑块 → 从左到右的可见文本片段（丢掉分隔符与首页之类导航词）。"""
    text = html_module.unescape(block or u"")
    text = _TAG_RE.sub(u"\n", text)
    tokens = []
    for line in text.split(u"\n"):
        token = _SPACE_RE.sub(u" ", line).strip(
            u" >/|·.,，。:：;；-_（）()[]【】\u00a0")
        if not token:
            continue
        if token.lower() in _BREADCRUMB_NOISE or token in _BREADCRUMB_NOISE:
            continue
        tokens.append(token)
    return tokens


def _category_from_heading(text):
    """从 `<h1>` / `<title>` 文本里取分类名：先切掉头尾的站名片段再清洗。

    站点标题常见形态是「示例分类 - 某某影视」，`clean_title` 会挑最长的一段
    （那就是站名），所以这里先从尾部丢掉「××网 / ××视频」这类片段。
    """
    plain = _plain_text(text)
    if not plain:
        return u""
    segments = [item.strip() for item in _TITLE_SEP_RE.split(plain) if item.strip()]
    if not segments:
        return u""
    trimmed = list(segments)
    while len(trimmed) > 1 and _SITE_HINT_RE.search(trimmed[-1]):
        trimmed.pop()
    name = pageparse.clean_title(u" ".join(trimmed) or plain)
    if not name and len(segments) > 1:
        name = pageparse.clean_title(segments[0])
    return name


_NAV_ANCHOR_RE = re.compile(
    r"<\s*a\b[^>]*?href=[\"'](?P<href>[^\"'<>]+)[\"'][^>]*>"
    r"(?P<text>.*?)</\s*a\s*>", re.IGNORECASE | re.DOTALL)
# 列表地址的分页后缀：71-2.html 与 71.html 归一到同一条导航链接
_PAGE_SUFFIX_RE = re.compile(r"-\d+(?=\.?[a-z]*$)")
_SEO_PAGE_RE = re.compile(r"第\s*\d+\s*[页集部话回]")
# 实测这类站点没有 <h1>、也没有面包屑，只有 SEO 长标题：
#   示例分类-示例分类-经典示例分类-最新示例分类推荐-第1页 - 站名…
_SEO_JUNK_TOKENS = (u"最新", u"经典", u"推荐", u"热门", u"大全", u"排行",
                    u"榜单", u"更新", u"更多", u"在线", u"观看", u"免费",
                    u"网站", u"影片", u"视频", u"综艺", u"电视剧", u"电影")


def _nav_page_key(url):
    """把 ``/list/71-2.html`` 与 ``/list/71.html`` 归一成同一个键。"""
    try:
        parsed = urllib.parse.urlsplit(url or u"")
    except ValueError:
        return None
    path = _PAGE_SUFFIX_RE.sub(u"", parsed.path or u"")
    return (parsed.netloc.lower(), path.rstrip(u"/"), parsed.query)


def _page_key_text(key):
    """把 `_nav_page_key` 的三元组拼成稳定字符串（要过 JSON，别拿元组当值）。"""
    netloc, path, query = key
    return u"%s%s%s" % (netloc, path, u"?" + query if query else u"")


def _nav_category(text, page_url):
    """导航里「指向本页」的那条锚文本就是分类名（真站实测到的分类名（具体值不写进代码））。

    两个坑（都实测踩过）：分页条里的 ``71-2.html`` 归一后也等于本页，锚文本
    只是页码「2」；当前页在分页条里也常写成 ``71.html`` + 文本「1」。所以
    带分页后缀的链接一律跳过，纯数字锚文本也跳过。
    """
    want = _nav_page_key(page_url)
    if want is None or not want[1]:
        return u""
    best = u""
    for match in _NAV_ANCHOR_RE.finditer(text):
        href = (match.group("href") or u"").strip()
        if not href or _PAGE_SUFFIX_RE.search(
                urllib.parse.urlsplit(urllib.parse.urljoin(page_url, href)).path
                or u""):
            continue
        if _nav_page_key(urllib.parse.urljoin(page_url, href)) != want:
            continue
        name = _category_from_heading(match.group("text"))
        if not name or name.isdigit():
            continue
        if not best or len(name) < len(best):
            best = name
    return best


def _category_from_seo(raw):
    """从 SEO 长标题里剥出分类名：去页码 → 切片段 → 去 SEO 噪声词 → 取最短。"""
    base = _category_from_heading(raw)
    if not base:
        return u""
    base = _SEO_PAGE_RE.sub(u"", base)
    fragments = [item.strip()
                 for item in re.split(r"[-_|，,、/]+", base) if item.strip()]
    cleaned = []
    for fragment in fragments:
        stripped = fragment
        for token in _SEO_JUNK_TOKENS:
            stripped = stripped.replace(token, u"")
        stripped = stripped.strip(u" -_·:：")
        if stripped and stripped not in cleaned:
            cleaned.append(stripped)
    if not cleaned:
        return u""
    return min(cleaned, key=len)


def extract_category(page_html, page_url=u""):
    """当前分类名（真站实测到的分类名（具体值不写进代码））。

    取法依次是：导航里指向本页的链接 → `<h1>` → 面包屑 → `<title>`。
    真站上前三者都不存在，只剩 SEO 长标题，所以标题这条要走
    `_category_from_seo` 去掉页码与「最新/经典/推荐」这类噪声词，
    否则组名会变成一整串关键词（实测踩过）。
    取不到返回空串，由调用方兜默认组名。
    """
    try:
        text = page_html or u""
        if not text.strip():
            return u""
        name = _nav_category(text, page_url)
        if not name:
            for pattern in (_H1_RE, _TITLE_RE):
                match = pattern.search(text)
                if not match:
                    continue
                name = _category_from_heading(match.group(1))
                if name:
                    break
        if not name:
            for match in _BREADCRUMB_RE.finditer(text):
                tokens = _breadcrumb_tokens(match.group(1))
                if not tokens:
                    continue
                # 面包屑最后一个非首页文本就是当前分类
                name = _category_from_heading(tokens[-1])
                if name:
                    break
        if name and (_SEO_PAGE_RE.search(name) or (
                len(name) > 24 and (u"-" in name or u"_" in name))):
            # 标题里带「第N页」就一定不是分类名本身
            shorter = _category_from_seo(name)
            if shorter:
                name = shorter
        return (name or u"")[:_MAX_CATEGORY_CHARS]
    except Exception:  # pragma: no cover
        logger.debug(u"分类名解析失败", exc_info=True)
        return u""


# ----------------------------------------------------------------------
# 分页
# ----------------------------------------------------------------------
def next_page_url(url):
    """下一页地址：``/list/71.html`` → ``71-2.html`` → ``71-3.html`` …

    已是 ``-N`` 就 +1；不是 `.html` 结尾 / 无法判定返回 None。
    **不要**用分页导航的页码判断有没有下一页（实测导航只标 1–5、实际十几页，
    且不存在的页也回 HTTP 200 只是 0 个条目），调用方按「0 条目 / 全是重复条目」
    收尾。
    """
    try:
        text = (url or u"").strip()
        if not text:
            return None
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if not parsed.netloc:
            return None
        path = parsed.path or u""
        if not path.lower().endswith(_HTML_SUFFIX):
            return None
        stem = path[:-len(_HTML_SUFFIX)]
        match = _PAGED_STEM_RE.match(stem)
        if match:
            prefix = match.group("prefix")
            page = int(match.group("page")) + 1
        else:
            prefix = stem
            page = 2
        if not prefix:
            return None
        nxt = u"%s-%d%s" % (prefix, page, _HTML_SUFFIX)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, nxt,
                                        parsed.query, u""))
    except Exception:  # pragma: no cover - 兜底
        logger.debug(u"下一页地址判定失败: %s", url, exc_info=True)
        return None


# ----------------------------------------------------------------------
# 播放页 → 媒体地址
# ----------------------------------------------------------------------
def resolve_media(page_html, page_url=u""):
    """播放页 HTML → ``{"media_url", "kind", "title"}``。

    复用 `pageparse.extract_candidates`（实测播放页里媒体地址写在内联
    ``var player_aaaa = {..., "url": "…index.m3u8", ...}`` 配置里，斜杠是
    转义过的，解码由 pageparse 处理），只在 hls / dash / 直链里取分值最高的
    一条。取不到时 ``media_url`` 为空串（不抛异常），标题仍尽量返回。
    对外的 ``kind`` 只会是 hls / dash / file 三种（pageparse 里的 direct 是
    同一种直链，这里统一写成 file）。播放页地址先用 `play_url_candidates`
    从详情页里挑，本函数只负责「拿到播放页 HTML 之后」那一步，语义未变。
    """
    try:
        text = page_html or u""
        title = pageparse.extract_title(text)
        best = None
        for item in pageparse.extract_candidates(text, page_url or u""):
            if item.get("kind") not in _MEDIA_KINDS:
                continue
            if not (item.get("url") or u""):
                continue
            if best is None or int(item.get("score") or 0) > int(
                    best.get("score") or 0):
                best = item
        if best is None:
            return {"media_url": u"", "kind": u"", "title": title or u""}
        kind = best.get("kind") or u""
        if kind == u"direct":
            kind = u"file"
        return {"media_url": best.get("url") or u"", "kind": kind,
                "title": title or u""}
    except Exception:  # pragma: no cover
        logger.debug(u"播放页媒体地址解析失败", exc_info=True)
        return {"media_url": u"", "kind": u"", "title": u""}


# ----------------------------------------------------------------------
# 入口壳：真入口藏在内联 JS / meta refresh 里
# ----------------------------------------------------------------------
# 字符串数组赋给变量：`var X = ["a/", "b/"]`（var / let / const 都可省）
_JS_ARRAY_RE = re.compile(
    r"""(?<![\w.$])(?P<var>[A-Za-z_$][\w$]*)\s*=\s*"""
    r"""\[(?P<body>[^\[\]{}]{1,4000})\]""")
# 跳转语句：window.location.href = X[...] / location.href=X[...] /
# location.replace(X[...]) / location = ["a/","b/"][0]
_JS_JUMP_RE = re.compile(
    r"""(?:\b(?:window|self|top|document)\s*\.\s*)?\blocation\b"""
    r"""\s*(?:\.\s*(?:href|replace|assign))?"""
    r"""\s*(?:=|\()\s*"""
    r"""(?:\[(?P<inline>[^\[\]{}]{1,4000})\]|"""
    r"""(?P<var>[A-Za-z_$][\w$]*)\s*\[)""", re.IGNORECASE)
_JS_STRING_RE = re.compile(r"""["']([^"'\\\r\n]{1,600})["']""")
_META_TAG_RE = re.compile(r"<\s*meta\b([^>]*)>", re.IGNORECASE)


def _js_strings(body):
    """数组体里的字符串项（去掉引号）；空白项丢掉。"""
    out = []
    for value in _JS_STRING_RE.findall(body or u""):
        value = value.strip()
        if value:
            out.append(value)
    return out


def _js_jump_targets(page_html):
    """内联 JS 里「字符串数组赋给变量 + 之后被 location 用作跳转目标」。

    变量名**不写死**（实测叫 urlList，但按结构找）：先从跳转语句里记下被取下标
    的变量名，再回头收这些变量赋的字符串数组；跳转语句里直接写数组字面量的也
    收（排在具名数组之后）。两者都要求出现 ``location`` 跳转结构，页面上别的
    字符串数组（图片列表之类）不会被误当入口。
    """
    text = page_html or u""
    names = set()
    inline = []
    for match in _JS_JUMP_RE.finditer(text):
        name = match.group("var")
        if name:
            names.add(name.lower())
        elif match.group("inline"):
            inline.append(match.group("inline"))
    out = []
    if names:
        for match in _JS_ARRAY_RE.finditer(text):
            if match.group("var").lower() not in names:
                continue
            out.extend(_js_strings(match.group("body")))
    for body in inline:
        out.extend(_js_strings(body))
    return out


def _meta_refresh_targets(page_html):
    """``<meta http-equiv="refresh" content="0;url=...">`` 里的跳转地址。"""
    out = []
    for match in _META_TAG_RE.finditer(page_html or u""):
        attrs = _attrs(match.group(1))
        key = (attrs.get("http-equiv") or attrs.get("name") or u"").strip()
        if key.lower() != u"refresh":
            continue
        for part in (attrs.get("content") or u"").split(u";"):
            head, sep, tail = part.strip().partition(u"=")
            if not sep or head.strip().lower() != u"url":
                continue
            value = tail.strip().strip(u"'\"")
            if value:
                out.append(value)
    return out


def _anchor_targets(page_html, page_url):
    """页面里本来就有的 ``<a href>``（入口壳偶尔也用真链接）。

    空 href、纯锚点，以及指回本页自己的那一条都跳过。
    """
    out = []
    own = _nav_page_key(_absolute(page_url, u"") or page_url)
    for match in _NAV_ANCHOR_RE.finditer(page_html or u""):
        href = (match.group("href") or u"").strip()
        if not href or href.startswith(u"#"):
            continue
        absolute = _absolute(href, page_url)
        if not absolute:
            continue
        if own is not None and _nav_page_key(absolute) == own:
            continue
        out.append(absolute)
    return out


def _entrance_values(page_html, page_url, anchors):
    """入口候选，按可信度排：JS 数组跳转 → meta refresh → ``<a href>``。"""
    values = _js_jump_targets(page_html)
    values.extend(_meta_refresh_targets(page_html))
    if anchors:
        values.extend(_anchor_targets(page_html, page_url))
    return values


def extract_entrances(page_html, page_url=u""):
    """入口壳页面里的候选跳转地址（绝对、已同域过滤、按可信度排序）。

    站点根地址是一 KB 出头的壳：整页一个 ``<a href>`` 分类链接都没有，真入口
    只写在内联 JS 里 —— 字符串数组赋给一个变量，之后被
    ``window.location.href = 变量[随机下标]`` 用作跳转目标。变量名**不写死**，
    按「赋值给变量的字符串数组 + 之后被 window.location 用作跳转目标」这个结构
    找，``var X=[...]`` / ``X=[...]`` 配 ``window.location.href=X[...]`` 与
    ``location.href=X[...]`` 都认。来源按可信度依次是：

      a) 上面这种内联 JS 数组跳转（实测就是它）；
      b) ``<meta http-equiv="refresh" content="0;url=...">``；
      c) 页面里本来就有的 ``<a href>``（若存在）。

    数组里是相对路径（中文目录，如 ``力争上游/``），已按 page_url 解析成绝对
    地址返回，**返回的是解码后的原始路径、没有 percent-encode**：要发请求的
    一方自己 `urllib.parse.quote`（本模块不碰编码）。异域候选（广告壳）已剔
    掉；page_url 为空时无从判同域，返回空列表。
    """
    try:
        if not (page_html or u"").strip():
            return []
        kept, _skipped = filter_same_host(
            _entrance_values(page_html, page_url or u"", True),
            page_url or u"")
        return kept
    except Exception:  # pragma: no cover
        logger.debug(u"入口跳转解析失败", exc_info=True)
        return []


# ----------------------------------------------------------------------
# 分类导航（实测一趟 42 条）
# ----------------------------------------------------------------------
def extract_categories(page_html, page_url=u""):
    """当前页导航里的**全部**分类列表页。

    返回 ``[{"url": 绝对地址, "name": 分类名, "page_key": 稳定去重键}]``，
    按页面出现顺序、按 page_key 去重。规则全是从当前页自己的链接结构里学的，
    没有任何站点专有路径词：

      - 只取同域（异域链接一律是广告）；
      - 只取「/<目录>/<数字>.html」这一族编号地址，且目录必须等于**分类目录**
        （当前页所在目录最可信；当前页目录里没有编号链接时退到出现过分页条的
        目录，再退到编号链接最多的目录）。条目详情地址在另一个目录下，因此
        天然被排除 —— 分类目录与条目目录都是这样学出来的，不写死；
      - 末段带「-N」分页后缀的是分页条、锚文本是纯数字的是页码，都不算分类；
      - 分类名沿用 `_category_from_seo` 清洗（剥掉「第N页」「最新/经典/推荐」
        这类噪声）；剥完是空串就留空串，不瞎编；
      - ``page_key`` 是 `_nav_page_key` 的字符串形式（host + 去掉页码后缀的
        路径 + 查询串），能直接过 JSON，调用方拿它当去重键。

    分页导航标的页数不可信（实测标 1–5、实际 11 页以上），这里只管「这一页
    导航里有哪些分类」，翻不翻页由调用方定。
    """
    try:
        return _extract_categories(page_html or u"", page_url or u"")
    except Exception:  # pragma: no cover
        logger.debug(u"分类导航解析失败", exc_info=True)
        return []


def _extract_categories(page_html, page_url):
    if not (page_html or u"").strip():
        return []
    links = _numbered_links(page_html, page_url)
    if not links:
        return []
    category_dir = _learn_category_dir(links, page_url)
    if not category_dir:
        return []
    result = []
    seen = set()
    for directory, paged, absolute, anchor_text in links:
        if directory != category_dir or paged:
            continue                       # 换目录的、带分页后缀的都不是分类
        key = _nav_page_key(absolute)
        if key is None or key in seen:
            continue
        name = _plain_text(anchor_text)
        if name.isdigit():                 # 纯数字锚文本是页码，不是分类名
            continue
        seen.add(key)
        cleaned = _category_from_seo(name) or u""
        result.append({u"url": absolute,
                       u"name": cleaned[:_MAX_CATEGORY_CHARS],
                       u"page_key": _page_key_text(key)})
    return result


# ----------------------------------------------------------------------
# 播放页候选（详情页 HTML → 该挨个去抓的地址）
# ----------------------------------------------------------------------
def play_url_candidates(detail_html, detail_url=u""):
    """详情页里可能的播放页地址（绝对、同域、已去重、按可信度排序）。

    实测播放页地址是从详情 id 推出来的另一条编号地址，末段多两段「集-话」
    后缀（``/<目录>/<id>-1-1.html`` 就是第 1 集第 1 话那一版）；同一 id 还常
    挂着几条别的线路 / 别的话。这里**不拼模板**，只从详情页现有链接里挑：

      1. id 与详情页完全相同、且带 ``-1-1``「集-话」后缀的排最前（同 id 里
         目录跟详情目录不同的又优先，实测播放页就在另一个目录下）；
      2. 同 id、末段带两段以上数字（别的线路 / 别的集话）；
      3. 同 id、末段带一段数字；
      4. 同 id、末段就是 ``<id>.html`` 但在别的目录下。

    排序键 ``(可信度, 目录是否不同于详情目录, 出现顺序)`` 稳定，同分不会抖。
    id 认不出来（detail_url 为空或末段不是数字）时只收「集-话」形态的链接；
    detail_url 为空时连同域都判不了，返回空列表。调用方按顺序挨个抓，抓到
    `resolve_media` 能解出东西的那一条为止。
    """
    try:
        return _play_url_candidates(detail_html or u"", detail_url or u"")
    except Exception:  # pragma: no cover
        logger.debug(u"播放页候选解析失败", exc_info=True)
        return []


def _play_url_candidates(page_html, detail_url):
    if not (page_html or u"").strip():
        return []
    own = _absolute(detail_url, u"") or detail_url
    if not own:
        return []
    detail_id = _item_id_of(own)
    detail_dir = _path_dir(_path_of(own))
    own_path = _path_of(own)
    scored = []
    seen = set()
    order = 0
    for href, _text in _all_hrefs(page_html):
        absolute = _absolute(href, detail_url)
        if not absolute or absolute in seen:
            continue
        if not same_host(absolute, detail_url):
            continue
        path = _path_of(absolute)
        if own_path and path == own_path:
            continue                       # 详情页自己
        segments = _numeric_segments(path)
        if not segments:
            continue
        tail = segments[1:]
        if detail_id:
            if segments[0] != detail_id:
                continue
        elif len(tail) < 2:
            continue     # 认不出详情 id 时只收「集-话」形态的链接
        if len(tail) == 2 and tail[0] == u"1" and tail[1] == u"1":
            rank = 0
        elif len(tail) >= 2:
            rank = 1
        elif len(tail) == 1:
            rank = 2
        else:
            rank = 3
        seen.add(absolute)
        scored.append((rank, 0 if _path_dir(path) != detail_dir else 1,
                       order, absolute))
        order += 1
    scored.sort()
    return [item[3] for item in scored]


def _all_hrefs(page_html):
    """页面里所有锚点的 ``(href, 锚文本)``（不做同域过滤，交给调用方）。"""
    out = []
    for match in _NAV_ANCHOR_RE.finditer(page_html or u""):
        href = (match.group("href") or u"").strip()
        if href:
            out.append((href, match.group("text")))
    return out


# ----------------------------------------------------------------------
# 页面形态判定：调用方据此决定跟入口、跟分类还是直接翻页
# ----------------------------------------------------------------------
def _looks_like_shell(page_html, page_url):
    """像不像入口壳：整页没有任何同域「编号地址」。

    实测入口壳一个 href 都没有；落地页 / 详情页 / 播放页都带成排的分类导航，
    所以拿这条区分「壳」和「正常页」，免得播放页因为几个导航链接被判成入口。
    """
    for href, _text in _all_hrefs(page_html):
        absolute = _absolute(href, page_url)
        if not absolute or not same_host(absolute, page_url):
            continue
        if _numeric_segments(_path_of(absolute)):
            return False
    return True


def classify_page(page_html, page_url=u""):
    """判断页面形态，供调用方决定下一步。

    返回 ``{"kind": "list"|"detail"|"play"|"entrance"|"empty"|"unknown",
    "items": [...], "categories": [...], "entrances": [...],
    "category": "分类名"}``，五个键永远都在（用不到的就是空列表 / 空串）。
    ``items`` / ``categories`` 不管判成哪种形态都照实填（播放页顶着的导航链接
    也会进 ``categories``，只是不因此被判成列表页）；``category`` 只在
    ``kind == "list"`` 时填。

    判定顺序（实测形态决定的，别改）：有条目 → ``list``；无条目但当前页目录里
    有分类导航 → ``list``（0 条目的空列表页，实测不存在的页也回 200）；无条目
    但有入口跳转候选 → ``entrance``；内联播放器配置能解出媒体地址 → ``play``；
    页面有内容却什么都没解析出来 → ``empty``；HTML 本身是空的 → ``unknown``。

    入口候选这里用的是**严格版**：只认 JS 跳转与 meta refresh，整页没有任何
    编号链接（像壳）时才去看 ``<a href>``，比 `extract_entrances` 严；否则播放
    页顶着的导航链接会把它判成入口。``kind`` 目前不会返回 ``detail``（详情页
    没有独立特征，调用方拿 `play_url_candidates` 有没有货自己判）。
    """
    try:
        return _classify_page(page_html or u"", page_url or u"")
    except Exception:  # pragma: no cover
        logger.debug(u"页面形态判定失败", exc_info=True)
        return {u"kind": u"unknown", u"items": [], u"categories": [],
                u"entrances": [], u"category": u""}


def _classify_page(page_html, page_url):
    result = {u"kind": u"unknown", u"items": [], u"categories": [],
              u"entrances": [], u"category": u""}
    if not page_html.strip():
        return result                      # 连 HTML 都没有，形态判不了
    items = extract_items(page_html, page_url)
    categories = extract_categories(page_html, page_url)
    result[u"items"] = items
    result[u"categories"] = categories
    if items:
        result[u"kind"] = u"list"
        result[u"category"] = extract_category(page_html, page_url)
        return result
    if categories and _in_own_dir(categories, page_url):
        # 0 条目但当前页目录里有分类导航：这就是张空列表页（不存在的页也 200）
        result[u"kind"] = u"list"
        result[u"category"] = extract_category(page_html, page_url)
        return result
    entrances = _entrance_values(page_html, page_url,
                                 _looks_like_shell(page_html, page_url))
    kept, _skipped = filter_same_host(entrances, page_url)
    if kept:
        result[u"kind"] = u"entrance"
        result[u"entrances"] = kept
        return result
    media = resolve_media(page_html, page_url)
    if media.get(u"media_url"):
        result[u"kind"] = u"play"
        return result
    result[u"kind"] = u"empty"
    return result


def _in_own_dir(categories, page_url):
    """分类导航里有没有落在当前页自己目录里的（当前页是分类页的硬证据）。"""
    own = _path_dir(_path_of(page_url))
    if not own:
        return True                        # 说不清当前页在哪，别拦着
    for entry in categories:
        if _path_dir(_path_of(entry.get(u"url") or u"")) == own:
            return True
    return False
