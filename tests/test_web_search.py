# -*- coding: utf-8 -*-
"""网页搜索线索：360 结果解析与羽毛球类关键词召回。"""
import unittest
from unittest import mock

from app import sources, rules


SO_HTML = """<html><body>
<h3 class="res-title"><a href="https://www.so.com/link?m=abc" data-mdurl="https://example.com/a.html" rel="noopener">德清县羽毛球联赛报名通知</a></h3>
<div class="res-desc">2026年12月28日 - 德清县羽毛球联赛将于1月开赛，报名截止12月31日，地点德清县体育中心羽毛球馆。</div>
<h3 class="res-title"><a href="https://www.so.com/link?m=def" data-mdurl="https://example.com/b.html" rel="noopener">2018 年旧闻：羽毛球比赛</a></h3>
<div class="res-desc">2018年12月17日 - 往年旧比赛信息。</div>
<h3 class="title">其他人还搜了</h3>
</body></html>"""


class WebSearchTest(unittest.TestCase):
    def test_keyword_hits_badminton(self):
        ok, score, cat, hits = rules.search_prescreen("德清县羽毛球联赛开始报名，地点县体育中心羽毛球馆")
        self.assertTrue(ok)
        self.assertGreaterEqual(score, 26)
        self.assertIn("羽毛球", hits[0] + "".join(hits))

    def test_bing_keep_badminton(self):
        self.assertTrue(sources._bing_keep("德清羽毛球馆周末约球", ""))
        self.assertFalse(sources._bing_keep("德清县人民政府", ""))

    def test_so_search_parse(self):
        resp = mock.Mock(ok=True, status=200, text=SO_HTML, error="")
        with mock.patch.object(sources.http, "fetch", return_value=resp):
            rs = sources._so_search("德清 羽毛球 比赛 报名")
        self.assertEqual(len(rs), 2)
        self.assertEqual(rs[0]["link"], "https://example.com/a.html")
        self.assertIn("德清县羽毛球联赛报名通知", rs[0]["title"])
        self.assertEqual(rs[0]["pub"], "2026-12-28")
        self.assertEqual(rs[1]["pub"], "2018-12-17")

    def test_web_search_merges_and_dedupes(self):
        with mock.patch.object(sources, "_bing_rss", return_value=[{"title": "t", "link": "https://a.cn/x", "desc": "", "pub": ""}]), \
             mock.patch.object(sources, "_so_search", return_value=[
                 {"title": "t", "link": "https://a.cn/x", "desc": "", "pub": ""},
                 {"title": "t2", "link": "https://b.cn/y", "desc": "", "pub": ""}]):
            out = sources._web_search("德清 羽毛球 比赛 报名")
        self.assertEqual([r["link"] for r in out], ["https://a.cn/x", "https://b.cn/y"])

    def test_so_search_skips_so_com_ai_pages(self):
        html = ('<h3 class="res-title"><a href="/link?m=z" data-mdurl="https://ai.so.com/search/so123">德清停电通知</a></h3>'
                '<div class="res-desc">2026年12月29日 - 莫干山镇停电。</div>'
                '<h3 class="res-title"><a href="/link?m=y" data-mdurl="https://dqnews.zjol.com.cn/dqnews/system/2026/12/28/035.shtml">德清公交线路调整通知</a></h3>'
                '<div class="res-desc">2026年12月28日 - 德清公交线路调整。</div>')
        resp = mock.Mock(ok=True, status=200, text=html, error="")
        with mock.patch.object(sources.http, "fetch", return_value=resp):
            rs = sources._so_search("德清 停电 通知")
        self.assertEqual(len(rs), 1)
        self.assertIn("dqnews.zjol.com.cn", rs[0]["link"])

    def test_zjol_dqnews_subdomain_trusted(self):
        from app import policy
        self.assertTrue(policy.trust_url("https://dqnews.zjol.com.cn/dqnews/system/2026/12/28/035.shtml"))
        self.assertFalse(policy.trust_url("https://evil.zjol.com.cn/x"))

    def test_web_search_all_fail_raises(self):
        with mock.patch.object(sources, "_bing_rss", side_effect=RuntimeError("x")), \
             mock.patch.object(sources, "_so_search", side_effect=RuntimeError("y")):
            with self.assertRaises(sources.SourceError):
                sources._web_search("德清 羽毛球")


if __name__ == "__main__":
    unittest.main()