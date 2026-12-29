# -*- coding: utf-8 -*-
"""全国/国际新闻 RSS 源与跨地域 DIGEST 校验。"""
import unittest
from datetime import date, timedelta
from unittest import mock

from app import config, policy, rules, sources

TODAY = date.today()
RSS = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>测试</title>
<item><title>国务院办公厅印发基础教育高质量发展意见</title>
<link>https://www.gov.cn/zhengce/content/2026-12/29/content_1.htm</link>
<description>教育部就教师队伍建设、学校课后服务提出新规。</description>
<pubDate>{fresh}</pubDate></item>
<item><title>瑞莎推出开源双足机器人开发套件</title>
<link>https://www.ithome.com/0/1/2.htm</link>
<description>面向开发者，支持 AI 与大模型控制。</description>
<pubDate>{fresh}</pubDate></item>
<item><title>某地举办秋季车展</title>
<link>https://www.chinanews.com.cn/auto/1.shtml</link>
<description>多款汽车亮相，现场人气旺。</description>
<pubDate>{fresh}</pubDate></item>
<item><title>旧闻：某年苹果发布会回顾</title>
<link>https://www.ithome.com/0/1/3.htm</link>
<description>苹果 iPhone 发布会回顾。</description>
<pubDate>{old}</pubDate></item>
</channel></rss>"""


class _Resp:
    def __init__(self, text):
        self.ok = True
        self.status = 200
        self.text = text
        self.error = ""


def _cfg():
    return {
        "filters": {"max_age_days": 30},
        "sources": {"news_rss": {"enabled": True, "feeds": [{"name": "测试源", "url": "https://feed.test/rss"}],
                                 "keywords": ["教育部", "AI", "苹果", "开源"]}},
    }


class NewsRssTests(unittest.TestCase):
    def test_defaults_present(self):
        self.assertTrue(any("chinanews" in f["url"] for f in config.NEWS_FEEDS))
        self.assertTrue(any("ithome" in f["url"] for f in config.NEWS_FEEDS))
        self.assertTrue(any("gov.cn" in f["url"] for f in config.NEWS_FEEDS))
        self.assertIn("news_rss", config.DEFAULT_CONFIG["sources"])
        self.assertIn("ithome.com", policy.KNOWLEDGE_DOMAINS)

    def test_fetch_filters_old_and_irrelevant(self):
        from email.utils import format_datetime
        from datetime import datetime, timezone, timedelta as td
        fresh = format_datetime(datetime.now(timezone(timedelta(hours=8))))
        old = format_datetime(datetime.now(timezone(timedelta(hours=8))) - td(days=90))
        xml = RSS.format(fresh=fresh, old=old)
        with mock.patch.object(sources.http, "fetch", return_value=_Resp(xml)):
            items = sources.fetch_news_rss(_cfg(), None)
        titles = [it["title"] for it in items]
        self.assertEqual(len(items), 2)
        self.assertTrue(any("基础教育" in t for t in titles))
        self.assertTrue(any("机器人" in t for t in titles))
        self.assertFalse(any("车展" in t for t in titles))
        self.assertFalse(any("旧闻" in t for t in titles))
        self.assertTrue(all(it["source"] == "news_rss" and it["rule_level"] >= 50 for it in items))

    def test_global_digest_allowed_for_knowledge_url(self):
        body = "瑞莎推出 2499 元 mcDuck 开源双足机器人开发套件，面向开发者，支持 AI 控制。"
        it = {"id": "n1", "source": "news_rss", "title": "开源双足机器人开发套件发布", "summary": "",
              "article_text": body, "url": "https://www.ithome.com/0/1/2.htm",
              "published": TODAY.isoformat(), "category": "综合", "rule_level": 57, "payload": {}}
        raw = {"id": "n1", "decision": "DIGEST", "relevant": True, "valid": True, "category": "科技与认知",
               "title": "开源双足机器人开发套件发布", "why": "开源硬件与 AI 结合，适合开发者了解",
               "actions": [], "evidence": "瑞莎推出 2499 元 mcDuck 开源双足机器人开发套件",
               "event": {"kind": "科技进展", "subject": "mcDuck 开源双足机器人开发套件", "region": "不限地域",
                         "period": "2026-12-29", "phase": ""}}
        cfg = {"policy": {"enabled": True}, "filters": {"max_age_days": 30},
               "profile": {"location": "德清"}, "sources": {}}
        res = policy.model_result(it, raw, rules.rule_analyze(dict(it)), cfg, TODAY)
        self.assertEqual(res["decision"], "DIGEST")
        self.assertTrue(res["event_key"])

    def test_non_knowledge_domain_still_requires_verification(self):
        it = {"id": "n2", "source": "news_rss", "title": "t", "summary": "", "article_text": "某开源项目发布新版本，支持更多模型。",
              "url": "https://unknown-blog.example.com/post/1", "published": TODAY.isoformat(),
              "category": "综合", "rule_level": 57, "payload": {}}
        raw = {"id": "n2", "decision": "DIGEST", "relevant": True, "valid": True,
               "evidence": "某开源项目发布新版本", "event": {"kind": "科技进展", "subject": "某开源项目",
               "region": "不限地域", "period": "2026-12-29"}}
        res = policy.model_result(it, raw, rules.rule_analyze(dict(it)), {"filters": {"max_age_days": 30}}, TODAY)
        self.assertEqual(res["decision"], "VERIFY")


if __name__ == "__main__":
    unittest.main()


class DigestQualityTests(unittest.TestCase):
    def test_noise_titles_downgraded(self):
        from app import policy
        for t in ("联想 ThinkBook 六合一 AI PC 概念笔记本曝光",
                  "Lawnchair 16 Beta 1 发布：引入 Material 3 Expressive",
                  "影驰桌面 AI 工作站上市，13999 元起",
                  "UP主用 AI 工具制作 103 分钟动画电影",
                  "AI 时代个人能力与工具关系的深度分析"):
            self.assertTrue(policy.digest_is_noise({"title": t}), t)

    def test_real_news_not_downgraded(self):
        from app import policy
        for t in ("摩尔线程发布 MTT S6000 旗舰 GPU 及超节点",
                  "开源工具 nv-uefi-unlocker 解锁 RTX 40 系列隐藏 SM",
                  "Mistral 披露 Vibe 沙盒遭入侵，建议更换 API 密钥",
                  "两办印发 2027 年元旦春节通知：免收小型客车通行费",
                  "中办国办：基础教育高质量发展意见"):
            self.assertFalse(policy.digest_is_noise({"title": t}), t)

    def test_model_result_turns_noise_digest_to_ignore(self):
        it = {"id": "x", "source": "news_rss", "title": "某品牌 ThinkBook 概念本曝光",
              "summary": "", "article_text": "这是一款概念设计笔记本，预计明年展出。",
              "url": "https://www.ithome.com/0/9/9.htm", "published": TODAY.isoformat(),
              "category": "综合", "rule_level": 57, "payload": {}}
        raw = {"id": "x", "decision": "DIGEST", "relevant": True, "valid": True,
               "evidence": "这是一款概念设计笔记本", "event": {"kind": "科技进展", "subject": "概念本",
               "region": "不限地域", "period": "2026-12-29"}}
        cfg = {"policy": {"enabled": True}, "filters": {"max_age_days": 30}}
        self.assertEqual(policy.model_result(it, raw, rules.rule_analyze(dict(it)), cfg, TODAY)["decision"], "IGNORE")
