# -*- coding: utf-8 -*-
"""v0071 目录解析新增函数（全程离线：页面全是字符串 fixture，一条网络都不发）。

fixture 照实测站点的三种页面形态造，host 一律用假想的 ``fake.test``：

1. **入口壳**：整页没有分类链接，真入口写在内联 JS 的字符串数组里（变量名
   不固定），另有 ``<meta http-equiv="refresh">`` 与零星 ``<a href>`` 兜底；
   入口路径是中文，只能返回解码后的原始路径（要请求的人自己编码）。
2. **落地列表页**（苹果CMS 形态）：同域分类导航 42 条 + 另一个目录下的条目
   + 末段带 ``-N`` 的分页条 + 满页异域广告外链；其中一份 fixture 连
   ``video-unit`` 容器都没有（模板改名），条目只能按链接形态学出来。
3. **详情页**：挂着同一 id 的几条播放页候选（``<id>-1-1`` 那一版最可信），
   混着异域广告和别的条目链接。

被测的是 `same_host` / `filter_same_host` / `extract_entrances` /
`extract_categories` / `play_url_candidates` / `classify_page`，外加「条目
识别不再写死路径词」这条改造。
"""

from __future__ import absolute_import

import unittest

from dupcleaner import catalog

BASE = u"https://fake.test/"
LIST_URL = u"https://fake.test/a/71.html"
DETAIL_URL = u"https://fake.test/detail/215244.html"
PLAY_URL = u"https://fake.test/play/215244-1-1.html"


def entities(text):
    """把文字转成十进制数字字符实体（实测站点就是这么输出标题的）。"""
    return u"".join(u"&#%d;" % ord(ch) for ch in text)


# ----------------------------------------------------------------------
# 1. same_host
# ----------------------------------------------------------------------
class SameHostTest(unittest.TestCase):
    def test_same_host_basics(self):
        self.assertTrue(catalog.same_host(u"/a/71.html", LIST_URL))
        self.assertTrue(catalog.same_host(
            u"https://fake.test/b/1.html", LIST_URL))
        self.assertFalse(catalog.same_host(
            u"https://other.test/b/1.html", LIST_URL))

    def test_case_insensitive(self):
        self.assertTrue(catalog.same_host(
            u"HTTPS://FAKE.TEST/A/B.HTML", u"https://fake.test/x"))
        self.assertTrue(catalog.same_host(
            u"https://fake.test/x", u"HTTPS://Fake.Test/A/B.HTML"))

    def test_default_ports_are_equal_but_other_ports_are_not(self):
        self.assertTrue(catalog.same_host(
            u"http://fake.test:80/a", u"http://fake.test/b"))
        self.assertTrue(catalog.same_host(
            u"http://fake.test/a", u"http://fake.test:80/b"))
        self.assertTrue(catalog.same_host(
            u"https://fake.test:443/a", u"https://fake.test/b"))
        self.assertFalse(catalog.same_host(
            u"http://fake.test:8080/a", u"http://fake.test/b"))

    def test_www_prefix_is_external(self):
        self.assertFalse(catalog.same_host(
            u"https://www.fake.test/a", u"https://fake.test/b"))
        self.assertFalse(catalog.same_host(
            u"https://fake.test/a", u"https://www.fake.test/b"))

    def test_punycode_round_trips(self):
        unicode_url = u"https://中国.test/a"
        puny_url = u"https://xn--fiqs8s.test/b"
        self.assertTrue(catalog.same_host(unicode_url, puny_url))
        self.assertTrue(catalog.same_host(puny_url, unicode_url))

    def test_relative_and_unparsable(self):
        self.assertTrue(catalog.same_host(u"b/2.html", LIST_URL))
        self.assertTrue(catalog.same_host(u"//fake.test/x", LIST_URL))
        self.assertFalse(catalog.same_host(u"//other.test/x", LIST_URL))
        self.assertFalse(catalog.same_host(u"/a/b", u""))
        self.assertFalse(catalog.same_host(u"", LIST_URL))
        self.assertFalse(catalog.same_host(u"javascript:;", LIST_URL))
        self.assertFalse(catalog.same_host(u"ftp://fake.test/x", LIST_URL))
        self.assertFalse(catalog.same_host(None, LIST_URL))

    def test_scheme_is_not_compared(self):
        # 协议不参与比较：同一个 host 换了 http/https 还是一样的站
        self.assertTrue(catalog.same_host(
            u"http://fake.test/a", u"https://fake.test/b"))


# ----------------------------------------------------------------------
# 2. filter_same_host
# ----------------------------------------------------------------------
class FilterSameHostTest(unittest.TestCase):
    def test_ads_skipped_and_order_kept_and_deduped(self):
        urls = [u"/a/1.html",
                u"https://park-ads.test/lp/",
                u"/a/2.html",
                u"https://cdn-img.test/1.png",
                u"javascript:;",
                u"/a/1.html",                      # 重复：只留第一条
                u"https://fake.test/a/3.html"]
        kept, skipped = catalog.filter_same_host(urls, LIST_URL)
        self.assertEqual(kept, [u"https://fake.test/a/1.html",
                                u"https://fake.test/a/2.html",
                                u"https://fake.test/a/3.html"])
        # 2 条广告 + 1 条 javascript 被丢掉；重复那条不算「丢掉」
        self.assertEqual(skipped, 3)

    def test_relative_resolved_first(self):
        kept, skipped = catalog.filter_same_host(
            [u"/a/9.html", u"//fake.test/a/9.html"], LIST_URL)
        self.assertEqual(kept, [u"https://fake.test/a/9.html"])
        self.assertEqual(skipped, 0)

    def test_no_base_drops_everything(self):
        kept, skipped = catalog.filter_same_host(
            [u"/a/1.html", u"https://fake.test/a/2.html"], u"")
        self.assertEqual(kept, [])
        self.assertEqual(skipped, 2)

    def test_junk_input_never_raises(self):
        self.assertEqual(catalog.filter_same_host(None, LIST_URL), ([], 0))
        self.assertEqual(catalog.filter_same_host([], LIST_URL), ([], 0))
        kept, _skipped = catalog.filter_same_host(
            u"https://fake.test/a/1.html", LIST_URL)
        self.assertEqual(kept, [u"https://fake.test/a/1.html"])


# ----------------------------------------------------------------------
# 3. 入口壳
# ----------------------------------------------------------------------
JS_NAMED = (
    u'var urlList=["力争上游/","奋发图强/","持之以恒/"];'
    u'var wenhao="?v=1";'
    u'function myrefresh(){window.location.href='
    u'urlList[Math.floor(Math.random()*urlList.length)]+wenhao;}')
JS_NO_KEYWORD = u'urlList = ["力争上游/", "奋发图强/"];location.href=urlList[0];'
JS_INLINE = (u'window.location.href = ["力争上游/","奋发图强/"]'
             u'[Math.floor(Math.random()*2)];')


def shell_page(js=u"", extra=u""):
    """入口壳：一 KB 出头、整页没有 ``<a href>`` 分类链接、标题是实体编码。"""
    return u"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<title>&#19968;&#26412;&#36947;</title>
<meta name="keywords" content="&#19968;&#26412;&#36947;">
</head><body>
<div class="enter_button">力争上游</div>
<div class="enter_button">奋发图强</div>
<div class="enter_button">持之以恒</div>
<script type="text/javascript">{js}</script>
{extra}
</body></html>""".format(js=js, extra=extra)


class EntranceShellTest(unittest.TestCase):
    def test_named_array_with_window_location_href(self):
        self.assertEqual(
            catalog.extract_entrances(shell_page(JS_NAMED), BASE),
            [u"https://fake.test/力争上游/",
             u"https://fake.test/奋发图强/",
             u"https://fake.test/持之以恒/"])

    def test_array_without_keyword_and_plain_location_href(self):
        self.assertEqual(
            catalog.extract_entrances(shell_page(JS_NO_KEYWORD), BASE),
            [u"https://fake.test/力争上游/", u"https://fake.test/奋发图强/"])

    def test_inline_array_literal_jump(self):
        self.assertEqual(
            catalog.extract_entrances(shell_page(JS_INLINE), BASE),
            [u"https://fake.test/力争上游/", u"https://fake.test/奋发图强/"])

    def test_meta_refresh_and_anchors_come_after_js(self):
        extra = (u'<meta http-equiv="refresh" content="0;url=/兜底/">'
                 u'<a href="/持之以恒/">持之以恒</a>'
                 u'<a href="/力争上游/">JS 里已有</a>'
                 u'<a href="https://ad.test/x">广告</a>')
        self.assertEqual(
            catalog.extract_entrances(shell_page(JS_NO_KEYWORD, extra), BASE),
            [u"https://fake.test/力争上游/",     # 内联 JS 的两条在最前
             u"https://fake.test/奋发图强/",
             u"https://fake.test/兜底/",         # meta refresh 排第二
             u"https://fake.test/持之以恒/"])   # <a href> 排最后
        # 同一个地址只留可信度最高的那条：<a href> 里的「力争上游」被去掉
        self.assertEqual(
            catalog.extract_entrances(
                shell_page(u"", extra.replace(u"/持之以恒/", u"/力争上游/")),
                BASE),
            [u"https://fake.test/兜底/", u"https://fake.test/力争上游/"])

    def test_cross_domain_entrances_dropped(self):
        js = (u'var urlList=["力争上游/","https://ad-shell.test/land/",'
              u'"奋发图强/"];window.location.href=urlList[0];')
        extra = (u'<meta http-equiv="refresh" '
                 u'content="0;url=https://ad.test/x">')
        self.assertEqual(
            catalog.extract_entrances(shell_page(js, extra), BASE),
            [u"https://fake.test/力争上游/", u"https://fake.test/奋发图强/"])

    def test_only_anchor_entrances_when_no_js(self):
        html = (u'<html><body><a href="/力争上游/">一</a>'
                u'<a href="/奋发图强/">二</a>'
                u'<a href="#">三</a>'
                u'<a href="https://ad.test/p/">四</a></body></html>')
        self.assertEqual(catalog.extract_entrances(html, BASE),
                         [u"https://fake.test/力争上游/",
                          u"https://fake.test/奋发图强/"])

    def test_unrelated_string_arrays_are_not_entrances(self):
        js = (u'var slides=["/s/1.png","/s/2.png"];'
              u'var urlList=["力争上游/"];'
              u'window.location.href=urlList[0];')
        self.assertEqual(catalog.extract_entrances(shell_page(js), BASE),
                         [u"https://fake.test/力争上游/"])

    def test_array_without_jump_is_not_an_entrance(self):
        js = u'var junk=["/a/","/b/"];document.write(junk[0]);'
        self.assertEqual(catalog.extract_entrances(shell_page(js), BASE), [])

    def test_no_page_url_means_nothing_to_compare(self):
        self.assertEqual(catalog.extract_entrances(shell_page(JS_NAMED), u""),
                         [])

    def test_shell_has_no_categories_but_classifies_as_entrance(self):
        html = shell_page(JS_NAMED)
        self.assertEqual(catalog.extract_categories(html, BASE), [])
        verdict = catalog.classify_page(html, BASE)
        self.assertEqual(verdict[u"kind"], u"entrance")
        self.assertEqual(verdict[u"items"], [])
        self.assertEqual(verdict[u"categories"], [])
        self.assertEqual(len(verdict[u"entrances"]), 3)
        # 解码后的原始中文路径：解析层不 percent-encode
        self.assertIn(u"力争上游", verdict[u"entrances"][0])


# ----------------------------------------------------------------------
# 4. 分类导航
# ----------------------------------------------------------------------
CATEGORY_NAMES = [u"版块%02d" % index for index in range(1, 43)]


def nav_page():
    """落地列表页：42 条分类导航 + 30 条条目（另一个目录）+ 分页条 + 广告。"""
    parts = []
    for index, name in enumerate(CATEGORY_NAMES, start=1):
        parts.append(u'<li><a href="/a/%d.html">%s</a></li>' % (index, name))
    # 页码锚文本（纯数字）混在分类里：该跳过，而且不该顶掉已收的同一条
    parts.append(u'<a class="page-item" href="/a/9.html">5</a>')
    # 分页条：末段带 -N 后缀
    parts.append(u'<a class="page-item" href="/a/71-2.html">2</a>')
    parts.append(u'<a class="page-item" href="/a/71-3.html">3</a>')
    for index in range(1, 31):
        parts.append(u'<a href="/b/%d.html">%s</a>'
                     % (215000 + index, entities(u"片名%d" % index)))
    parts.append(u'<a href="https://park-ads.test/lp/">停放广告</a>')
    parts.append(u'<a href="https://nav.other.test/a/99.html">异域假分类</a>')
    return u"""<!DOCTYPE html>
<html><head><title>版块71 - 示例站点</title></head><body>
<h1 class="page-title">版块71</h1>
<div class="nav">{nav}</div>
<div class="list">{items}</div>
<div class="pag"><a href="/a/71-2.html">下一页</a></div>
</body></html>""".format(nav=u"\n".join(parts), items=u"\n".join(parts[42:]))


class CategoryNavTest(unittest.TestCase):
    def test_all_42_categories_found(self):
        got = catalog.extract_categories(nav_page(), LIST_URL)
        self.assertEqual(len(got), 42)
        self.assertEqual([entry[u"name"] for entry in got], CATEGORY_NAMES)
        self.assertEqual(got[0][u"url"], u"https://fake.test/a/1.html")
        self.assertEqual(got[41][u"url"], u"https://fake.test/a/42.html")

    def test_page_key_is_stable_string_and_dedupes(self):
        got = catalog.extract_categories(nav_page(), LIST_URL)
        keys = [entry[u"page_key"] for entry in got]
        self.assertEqual(len(set(keys)), 42)
        self.assertTrue(all(isinstance(key, str) for key in keys))
        self.assertEqual(keys[0], u"fake.test/a/1.html")
        # 同一分类换个写法（补 host）也只留一条
        html = nav_page() + (u'<a href="https://fake.test/a/1.html">重复</a>')
        again = catalog.extract_categories(html, LIST_URL)
        self.assertEqual(len(again), 42)

    def test_items_pagination_and_foreign_are_not_categories(self):
        urls = [entry[u"url"] for entry in catalog.extract_categories(
            nav_page(), LIST_URL)]
        self.assertFalse([u for u in urls if u"/b/" in u])
        self.assertFalse([u for u in urls if u.endswith(u"-2.html")])
        self.assertFalse([u for u in urls if not u.startswith(BASE[:-1])])
        self.assertNotIn(u"https://fake.test/a/71-2.html", urls)

    def test_names_are_cleaned_or_empty(self):
        html = (u'<a href="/a/50.html">第2页 最新青春</a>'
                u'<a href="/a/51.html">经典国漫</a>'
                u'<a href="/a/52.html"><img src="/s/1.png"></a>'
                u'<a href="/a/53.html">最新经典</a>')
        got = catalog.extract_categories(html, LIST_URL)
        # 名称剥掉「第N页」「最新/经典」噪声；剥完是空串就留空串，不瞎编
        self.assertEqual([entry[u"name"] for entry in got],
                         [u"青春", u"国漫", u"", u""])
        self.assertEqual(len(got), 4)

    def test_list_page_classifies_as_list(self):
        verdict = catalog.classify_page(nav_page(), LIST_URL)
        self.assertEqual(verdict[u"kind"], u"list")
        self.assertEqual(len(verdict[u"categories"]), 42)
        self.assertEqual(verdict[u"category"], u"版块71")
        # 带 nav 的列表页不会被当成入口（classify 用的是严格版候选）
        self.assertEqual(verdict[u"entrances"], [])


# ----------------------------------------------------------------------
# 5. 无 video-unit 容器的列表页：条目形态靠学
# ----------------------------------------------------------------------
def bare_list_page(item_dir=u"/b", extra=u""):
    """模板改名的落地页：一个 ``video-unit`` 都没有，条目只能按形态认。"""
    nav = u"".join(u'<a href="/a/%d.html">%s</a>' % (index, u"版块%d" % index)
                   for index in range(71, 80))
    items = u"".join(
        u'<div class="mod-item"><a href="{d}/{i}.html" target="_blank">'
        u'<div class="thumb"><img class="lazy" src="/s/lazy.png" '
        u'data-src="/s/{i}.png" alt="{t}"></div></a></div>'.format(
            d=item_dir, i=index, t=entities(u"片名%d" % index))
        for index in range(1, 6))
    return u"""<!DOCTYPE html>
<html><head><title>版块71 - 示例站点</title></head><body>
<h1 class="page-title">版块71</h1>
<div class="nav">{nav}</div>
<div class="list">{items}</div>
<a href="/c/900.html">孤零零一条不算条目</a>
<div class="pag"><a href="/a/71-2.html">2</a></div>
{extra}
</body></html>""".format(nav=nav, items=items, extra=extra)


class BareListPageTest(unittest.TestCase):
    def test_items_recognised_without_unit_class(self):
        items = catalog.extract_items(bare_list_page(), LIST_URL)
        self.assertEqual([item[u"item_id"] for item in items],
                         [u"1", u"2", u"3", u"4", u"5"])
        first = items[0]
        self.assertEqual(first[u"title"], u"片名1")
        self.assertEqual(first[u"detail_url"], u"https://fake.test/b/1.html")
        self.assertEqual(first[u"cover_url"], u"https://fake.test/s/1.png")
        self.assertEqual(first[u"play_url"],
                         u"https://fake.test/b/1-1-1.html")
        # 分类目录（当前页目录）与只有一条链接的目录都不算条目
        self.assertFalse([i for i in items if u"/a/" in i[u"detail_url"]])
        self.assertFalse([i for i in items if u"/c/" in i[u"detail_url"]])

    def test_play_dir_from_detail_word_tail(self):
        items = catalog.extract_items(bare_list_page(u"/xdetail"),
                                      u"https://fake.test/list/71.html")
        self.assertEqual(items[0][u"detail_url"],
                         u"https://fake.test/xdetail/1.html")
        self.assertEqual(items[0][u"play_url"],
                         u"https://fake.test/xplay/1-1-1.html")

    def test_play_dir_learned_from_episode_links(self):
        extra = u'<a href="/xplay/9-1-1.html">播放</a>'
        items = catalog.extract_items(bare_list_page(u"/yd", extra),
                                      u"https://fake.test/list/71.html")
        self.assertEqual(items[0][u"detail_url"],
                         u"https://fake.test/yd/1.html")
        self.assertEqual(items[0][u"play_url"],
                         u"https://fake.test/xplay/1-1-1.html")

    def test_classify_bare_list_page(self):
        verdict = catalog.classify_page(bare_list_page(), LIST_URL)
        self.assertEqual(verdict[u"kind"], u"list")
        self.assertEqual(len(verdict[u"items"]), 5)
        self.assertEqual(len(verdict[u"categories"]), 9)
        self.assertEqual(verdict[u"category"], u"版块71")

    def test_stray_links_without_caption_are_not_items(self):
        """真条目之外那个「全是空锚文本」的目录不该混进来（实测残页就长这样）。"""
        stray = u"".join(u'<a href="/website/detail/id/%d.html"></a>' % index
                         for index in (213, 215, 216))
        items = catalog.extract_items(bare_list_page(extra=stray), LIST_URL)
        self.assertEqual([item[u"detail_url"] for item in items],
                         [u"https://fake.test/b/%d.html" % index
                          for index in range(1, 6)])

    def test_stub_page_with_only_nameless_links_has_no_items(self):
        """末页之后的残页：真条目一条没有，只剩几个没名字的零散链接。

        必须回 0 条目，翻页才能按「本页 0 条目」收尾；否则每个分类都要多翻
        好几页、还往库里塞一串标题只能兜底成「ID 213」的假条目。
        """
        stray = u"".join(u'<a href="/website/detail/id/%d.html"></a>' % index
                         for index in (213, 215, 216))
        page = u"""<!DOCTYPE html>
<html><head><title>版块71</title></head><body>
<div class="nav"><a href="/a/55.html">%s</a><a href="/a/63.html">%s</a></div>
%s</body></html>""" % (entities(u"国产精品"), entities(u"华语AV"), stray)
        self.assertEqual(catalog.extract_items(page, LIST_URL), [])
        verdict = catalog.classify_page(page, LIST_URL)
        self.assertEqual(verdict[u"kind"], u"list")
        self.assertEqual(verdict[u"items"], [])
        self.assertEqual([c[u"name"] for c in verdict[u"categories"]],
                         [u"国产精品", u"华语AV"])


# ----------------------------------------------------------------------
# 6. 播放页候选
# ----------------------------------------------------------------------
def detail_page():
    """详情页：同一 id 的几条播放候选 + 广告 + 别的条目 + 详情页自己。"""
    return u"""<!DOCTYPE html>
<html><head><title>{title} - 示例站点</title></head><body>
<div class="detail">
<a href="/detail/215244.html">当前页</a>
<a href="/play/215244-1-1.html">线路一 第1话</a>
<a href="/play/215244-1-2.html">线路一 第2话</a>
<a href="/play/215244-2-1.html">线路二 第1话</a>
<a href="/other/215244-9.html">备份</a>
<a href="/alt/215244.html">别的目录同号</a>
<a href="/detail/215244-1-1.html">同目录那一版</a>
<a href="https://ad-play.test/play/215244-1-1.html">广告里的播放链</a>
<a href="/play/999999-1-1.html">别的条目</a>
<a href="/a/71.html">动漫</a>
<a href="https://park-ads.test/lp/">停放广告</a>
</div></body></html>""".format(title=entities(u"片名"))


class PlayCandidateTest(unittest.TestCase):
    def test_same_id_episode_pair_comes_first(self):
        got = catalog.play_url_candidates(detail_page(), DETAIL_URL)
        self.assertEqual(got[0], u"https://fake.test/play/215244-1-1.html")
        self.assertEqual(got, [
            u"https://fake.test/play/215244-1-1.html",
            u"https://fake.test/detail/215244-1-1.html",
            u"https://fake.test/play/215244-1-2.html",
            u"https://fake.test/play/215244-2-1.html",
            u"https://fake.test/other/215244-9.html",
            u"https://fake.test/alt/215244.html"])

    def test_foreign_other_id_and_self_are_dropped(self):
        got = catalog.play_url_candidates(detail_page(), DETAIL_URL)
        self.assertTrue(catalog.same_host(got[0], DETAIL_URL))
        self.assertFalse([u for u in got if u"ad-play.test" in u])
        self.assertFalse([u for u in got if u"park-ads.test" in u])
        self.assertFalse([u for u in got if u"999999" in u])
        self.assertNotIn(u"https://fake.test/detail/215244.html", got)
        self.assertNotIn(u"https://fake.test/a/71.html", got)

    def test_stable_order_for_equal_rank(self):
        html = (u'<a href="/p/215244-1-1.html">后</a>'
                u'<a href="/q/215244-1-1.html">先</a>')
        first = catalog.play_url_candidates(html, DETAIL_URL)
        self.assertEqual(first, [u"https://fake.test/p/215244-1-1.html",
                                 u"https://fake.test/q/215244-1-1.html"])
        swapped = (u'<a href="/q/215244-1-1.html">先</a>'
                   u'<a href="/p/215244-1-1.html">后</a>')
        self.assertEqual(catalog.play_url_candidates(swapped, DETAIL_URL),
                         list(reversed(first)))

    def test_no_candidates_returns_empty(self):
        html = u'<a href="/a/71.html">动漫</a><a href="/b/1.html">条目</a>'
        self.assertEqual(catalog.play_url_candidates(html, DETAIL_URL), [])
        self.assertEqual(catalog.play_url_candidates(u"", DETAIL_URL), [])
        self.assertEqual(catalog.play_url_candidates(u"   ", DETAIL_URL), [])

    def test_no_detail_url_cannot_prove_same_host(self):
        self.assertEqual(catalog.play_url_candidates(detail_page(), u""), [])

    def test_without_detail_id_only_episode_shapes(self):
        html = (u'<a href="/p/777-1-1.html">话</a>'
                u'<a href="/a/71.html">分类</a>')
        self.assertEqual(catalog.play_url_candidates(html,
                                                    u"https://fake.test/x"),
                         [u"https://fake.test/p/777-1-1.html"])


# ----------------------------------------------------------------------
# 7. classify_page：播放页 / 空页 / 空 HTML
# ----------------------------------------------------------------------
def play_page():
    """播放页：内联 player_aaaa 里有 m3u8；顺带一条导航、一条别的话的链接。"""
    return u"""<!DOCTYPE html>
<html><head><title>正在播放_{title} - 示例站点</title></head><body>
<div class="player"><iframe src="/p/player.html"></iframe></div>
<script>var player_aaaa={{"flag":"play","encrypt":0,
"url":"http://m3u8.test/20260920/acd5/index.m3u8"}}</script>
<a href="/a/71.html">动漫</a>
<a href="/play/215244-1-2.html">第2话</a>
</body></html>""".format(title=entities(u"片名"))


class ClassifyPageTest(unittest.TestCase):
    def test_play_page(self):
        verdict = catalog.classify_page(play_page(), PLAY_URL)
        self.assertEqual(verdict[u"kind"], u"play")
        self.assertEqual(verdict[u"items"], [])
        self.assertEqual(verdict[u"entrances"], [])
        # 播放页顶着的导航链接照样列进 categories（只是不因此判成列表页：
        # 那些链接不在播放页自己的目录下）
        self.assertEqual([entry[u"url"] for entry in verdict[u"categories"]],
                         [u"https://fake.test/a/71.html"])
        self.assertEqual(verdict[u"category"], u"")

    def test_empty_page(self):
        html = u"<html><body><p>这一页一条链接都没有</p></body></html>"
        verdict = catalog.classify_page(html, LIST_URL)
        self.assertEqual(verdict[u"kind"], u"empty")
        for key in (u"items", u"categories", u"entrances"):
            self.assertEqual(verdict[key], [])
        self.assertEqual(verdict[u"category"], u"")

    def test_blank_html_is_unknown(self):
        for blank in (u"", u"   \n", None):
            verdict = catalog.classify_page(blank, LIST_URL)
            self.assertEqual(verdict[u"kind"], u"unknown")
            self.assertEqual(
                sorted(verdict),
                [u"categories", u"category", u"entrances", u"items", u"kind"])

    def test_zero_item_page_is_list(self):
        html = (u'<h1>版块71</h1><a href="/a/71-2.html">2</a>'
                u'<a href="/a/72.html">版块72</a>')
        verdict = catalog.classify_page(html, LIST_URL)
        self.assertEqual(verdict[u"kind"], u"list")
        self.assertEqual(verdict[u"items"], [])
        self.assertEqual([e[u"url"] for e in verdict[u"categories"]],
                         [u"https://fake.test/a/72.html"])

    def test_resolve_media_kind_only_three_values(self):
        media = catalog.resolve_media(play_page(), PLAY_URL)
        self.assertEqual(media[u"kind"], u"hls")
        self.assertTrue(media[u"media_url"].endswith(u"/index.m3u8"))


if __name__ == "__main__":
    unittest.main()
