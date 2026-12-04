# -*- coding: utf-8 -*-
"""苹果CMS / MacCMS 列表页解析（v0070，docs/DOWNLOAD_CONTRACT.md §19）。

纯字符串处理：**不发网络请求、不读写文件、不执行 JavaScript**。
输入「列表页 HTML + 该页地址」，输出条目列表 / 当前分类名 / 下一页地址；
播放页里的媒体地址由 `resolve_media` 复用 `pageparse` 提取。
抓取与翻页编排在 `downloads.DownloadService.parse_catalog`。

站点形态（已实测抓取确认，标题是十进制数字字符实体）::

    <a name="rdmonclick" href="/detail/215244.html" target="_blank"
       class="video-unit">
      <div class="video-unit__pic objectfit">
        <img src="/template/pondo/images/lazy.svg" data-src="https://cdn/1.png" />
      </div>
      <div class="video-unit__caption">&#12304;&#26080;&#30721;...&#12305;示例编号</div>
    </a>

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

# 条目详情地址 /detail/<id>.html（兜底模板没有 video-unit class 时按它认）
_DETAIL_ID_RE = re.compile(r"/detail/(\d+)", re.IGNORECASE)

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

# 播放地址模板（实测：/play/<id>-1-1.html 直接含 player_aaaa 配置）
_PLAY_PATH = u"/play/%s-1-1.html"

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
# `<h1>` / `<title>` 尾部常挂站名（「示例分类 - 某某影视站」），先切掉再清洗
_TITLE_SEP_RE = re.compile(u"[_|｜丨]+|\\s*[-–—]\\s+|\\s+[-–—]\\s*")
_SITE_HINT_RE = re.compile(
    u"(?:网|站|视频|影视|影院|映画|电影|频道|专区|资源|大全|在线|APP|app)$")

# 分页：/list/7.html → /list/7-2.html → /list/7-3.html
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
        scheme = u"http:" if (base_url or u"").lower().startswith(
            "http://") else u"https:"
        return scheme + text
    if not (base_url or u""):
        return text if lower.startswith(("http://", "https://")) else u""
    try:
        return urllib.parse.urljoin(base_url, text)
    except ValueError:
        return u""


def _item_id_of(href):
    """从详情地址里取条目 ID（优先 /detail/<id>.html，兜底末段数字）。"""
    match = _DETAIL_ID_RE.search(href or u"")
    if match:
        return match.group(1)
    try:
        path = urllib.parse.urlsplit(href or u"").path or (href or u"")
    except ValueError:
        path = href or u""
    numbers = re.findall(r"\d+", path.rsplit(u"/", 1)[-1])
    return numbers[-1] if numbers else u""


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


def _title_of(candidate):
    """条目标题：caption 块 → img alt → 「ID <条目号>」。"""
    inner = candidate.get("inner") or u""
    for match in _CAPTION_RE.finditer(inner):
        title = pageparse.clean_title(_plain_text(match.group(1)))
        if title:
            return title[:_MAX_TITLE_CHARS]
    for match in _ALT_RE.finditer(inner):
        title = pageparse.clean_title(_plain_text(match.group(1)))
        if title:
            return title[:_MAX_TITLE_CHARS]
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


def _extract_items(page_html, page_url):
    text = page_html or u""
    if not text.strip():
        return []
    found = _candidate_anchors(text)
    if not found:
        return []
    # 正常模板靠 class="video-unit" 认条目；改名了的站点退而求其次，
    # 按 /detail/<id>.html 认（只在一条 video-unit 都没命中时才这样）。
    unit_items = [item for item in found if item["unit"]]
    picked = unit_items or [item for item in found
                            if _DETAIL_ID_RE.search(item["href"])]
    result = []
    seen = set()
    for candidate in picked:
        item_id = candidate["item_id"]
        if item_id in seen:
            continue
        seen.add(item_id)
        href = candidate["href"]
        detail_url = _absolute(href, page_url) or href
        result.append({
            "item_id": item_id,
            "title": _title_of(candidate),
            "detail_url": detail_url,
            "play_url": _absolute(_PLAY_PATH % item_id, page_url)
            or (_PLAY_PATH % item_id),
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

    站点标题常见形态是「示例分类 - 某某影视站」，`clean_title` 会挑最长的一段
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
#   最新好看的示例分类-最新示例分类-经典示例分类-最新示例分类推荐-第1页 - 站名…
_SEO_JUNK_TOKENS = (u"最新", u"经典", u"推荐", u"热门", u"大全", u"排行",
                    u"榜单", u"更新", u"更多", u"在线", u"观看", u"免费",
                    u"网站", u"影片", u"视频", u"综艺", u"电视剧", u"电影")


def _nav_page_key(url):
    """把 ``/list/7-2.html`` 与 ``/list/7.html`` 归一成同一个键。"""
    try:
        parsed = urllib.parse.urlsplit(url or u"")
    except ValueError:
        return None
    path = _PAGE_SUFFIX_RE.sub(u"", parsed.path or u"")
    return (parsed.netloc.lower(), path.rstrip(u"/"), parsed.query)


def _nav_category(text, page_url):
    """导航里「指向本页」的那条锚文本就是分类名（实测「示例分类」）。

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
    """当前分类名（实测「示例分类」）。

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
    """下一页地址：``/list/7.html`` → ``71-2.html`` → ``71-3.html`` …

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

    复用 `pageparse.extract_candidates`（实测播放页里地址藏在
    ``var player_aaaa={...,"url":"https:\\/\\/…\\/index.m3u8",...}``，
    斜杠转义已由 pageparse 处理），只在 hls / dash / 直链里取分值最高的一条。
    取不到时 ``media_url`` 为空串（不抛异常），标题仍尽量返回。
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
        return {"media_url": best.get("url") or u"",
                "kind": best.get("kind") or u"",
                "title": title or u""}
    except Exception:  # pragma: no cover
        logger.debug(u"播放页媒体地址解析失败", exc_info=True)
        return {"media_url": u"", "kind": u"", "title": u""}
