# -*- coding: utf-8 -*-
"""核心逻辑单元测试（不联网）。运行：python -m unittest discover -s tests -v"""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import llm, rules, sources  # noqa: E402
from app import scheduler as scheduler_mod  # noqa: E402
from app.config import Config, DEFAULT_CONFIG, MASK, deep_merge  # noqa: E402
from app.db import DB  # noqa: E402
from app.notify import format_alert  # noqa: E402
from app.scheduler import Scheduler, is_silent  # noqa: E402


def _item(**kw):
    base = {"id": "t1", "title": "", "summary": "", "category": "综合", "rule_level": 0, "rule_reason": ""}
    base.update(kw)
    return base


class RulesTest(unittest.TestCase):
    def test_alarm_levels(self):
        s, r = rules.alarm_level("德清县气象台发布暴雨橙色预警信号")
        self.assertGreaterEqual(s, 88)
        self.assertIn("暴雨", r)
        s_red, _ = rules.alarm_level("湖州市气象台发布台风红色预警信号")
        self.assertGreaterEqual(s_red, 90)
        s_cancel, _ = rules.alarm_level("德清县气象台解除暴雨橙色预警信号")
        self.assertLess(s_cancel, 30)
        s_fire, _ = rules.alarm_level("某地气象台发布森林火险黄色预警信号")
        self.assertLessEqual(s_fire, 55)

    def test_weather_day_score(self):
        rain = {"date": "2026-06-01", "high": 26, "low": 22, "precip": 60,
                "day_info": "暴雨", "night_info": "大雨", "day_wind": "东北风3-5级", "night_wind": ""}
        s, r = rules.weather_day_score(rain)
        self.assertGreaterEqual(s, 86)
        self.assertIn("暴雨", r)

        calm = {"date": "2026-12-22", "high": 11, "low": -1, "precip": 0,
                "day_info": "晴", "night_info": "多云", "day_wind": "东北风微风", "night_wind": ""}
        s2, _ = rules.weather_day_score(calm)
        self.assertLess(s2, 55)

        hot = {"date": "2026-07-20", "high": 38, "low": 28, "precip": 0,
               "day_info": "晴", "night_info": "晴", "day_wind": "西南风微风", "night_wind": ""}
        s3, _ = rules.weather_day_score(hot)
        self.assertGreaterEqual(s3, 84)

        cold = {"date": "2027-01-10", "high": 1, "low": -6, "precip": 2,
                "day_info": "小雪", "night_info": "晴", "day_wind": "西北风5-7级", "night_wind": ""}
        s4, _ = rules.weather_day_score(cold)
        self.assertGreaterEqual(s4, 76)

        wind = {"date": "2026-08-01", "high": 30, "low": 25, "precip": 0,
                "day_info": "多云", "night_info": "多云", "day_wind": "东北风8-10级", "night_wind": ""}
        s5, _ = rules.weather_day_score(wind)
        self.assertGreaterEqual(s5, 78)

    def test_keyword_categories(self):
        cases = [
            ("2027年上半年软考报名时间公布", rules.CAT_EXAM),
            ("关于2026年下半年计算机软件资格考试成绩查询通知", rules.CAT_EXAM),
            ("德清县教育局公开招聘英语教师公告", rules.CAT_JOB),
            ("2026年湖州市公开招聘中小学教师简章", rules.CAT_JOB),
            ("德清县气象台发布暴雨橙色预警信号", rules.CAT_WEATHER),
            ("近期流感高发，儿童如何预防手足口病和诺如病毒", rules.CAT_HEALTH),
            ("德清县部分区域计划停水通知", rules.CAT_LOCAL),
        ]
        for text, expected in cases:
            score, hits, cat = rules.keyword_score(text)
            self.assertEqual(cat, expected, "text=%s score=%s hits=%s" % (text, score, hits))
            self.assertGreater(score, 0)

    def test_rule_analyze_weather_actions(self):
        item = _item(title="德清县气象台发布暴雨橙色预警信号",
                     summary="预计未来3小时德清县部分地区降水量将达50毫米以上",
                     category="天气预警", rule_level=91, rule_reason="暴雨橙色预警信号")
        r = rules.rule_analyze(item)
        self.assertGreaterEqual(r["level"], 91)
        self.assertLessEqual(r["level"], 100)
        self.assertGreaterEqual(len(r["actions"]), 3)
        joined = "".join(r["actions"])
        self.assertIn("低洼", joined)
        self.assertIn("隧道", joined)
        self.assertEqual(r["analyzed_by"], "rule")

    def test_rule_analyze_health_actions(self):
        item = _item(title="浙江进入流感高发季，疾控发布健康提示：儿童和老人为重点人群",
                     summary="流感、新冠等呼吸道传染病高发，建议备好退热药和口罩",
                     category="公共卫生", rule_level=66, rule_reason="命中关键词：流感")
        r = rules.rule_analyze(item)
        joined = "".join(r["actions"])
        self.assertIn("对乙酰氨基酚", joined)
        self.assertIn("口罩", joined)

    def test_rule_analyze_job_exam(self):
        job = rules.rule_analyze(_item(title="德清县教育局公开招聘英语教师公告", rule_level=84,
                                       rule_reason="命中关键词：英语教师"))
        self.assertEqual(job["category"], rules.CAT_JOB)
        self.assertIn("教师资格证", "".join(job["actions"]))
        exam = rules.rule_analyze(_item(title="2027年上半年软考报名时间公布", rule_level=76,
                                        rule_reason="命中关键词：软考、报名时间"))
        self.assertEqual(exam["category"], rules.CAT_EXAM)
        self.assertIn("bm.ruankao.org.cn", "".join(exam["actions"]))

    def test_extract_deadline(self):
        from datetime import date, timedelta
        d = (date.today() + timedelta(days=30)).isoformat()
        self.assertEqual(rules.extract_deadline("报名截止 %s，请按时完成" % d), d)
        d2 = date.today() + timedelta(days=20)
        self.assertEqual(rules.extract_deadline("请于%d年%d月%d日前完成报名" % (d2.year, d2.month, d2.day)),
                         d2.isoformat())
        self.assertEqual(rules.extract_deadline("没有日期"), "")
        self.assertEqual(rules.extract_deadline("旧日期 2020-01-01"), "")

    def test_rule_analyze_signup_uses_status_level(self):
        r = rules.rule_analyze(_item(
            source="ruankao_signup",
            title="软考报名平台（浙江考区）时间窗口：2026-08-14 10:00 ~ 2026-08-20 16:00",
            summary="全国计算机技术与软件专业技术资格（水平）考试网上报名平台，报名、缴费均须在规定时间内完成",
            category="软考", rule_level=18, rule_reason="当前没有进行中的浙江软考报名窗口",
        ))
        self.assertEqual(r["level"], 18)

    def test_rule_analyze_job_cap(self):
        r = rules.rule_analyze(_item(title="德清县教育局公开招聘英语教师公告",
                                     summary="英语教师 公开招聘 教师资格 招聘 教师 报名",
                                     rule_level=84, rule_reason="英语教师"))
        self.assertLessEqual(r["level"], 92)
        self.assertEqual(r["category"], rules.CAT_JOB)

    def test_rule_analyze_public_notice_capped(self):
        r = rules.rule_analyze(_item(
            title="湖州市人社局：浙江省湖州市2026年市属事业单位公开招聘工作人员入围体检人员递补名单（一）",
            summary="浙江省湖州市2026年市属事业单位公开招聘工作人员入围体检人员递补名单",
            category="本地民生", rule_level=30, rule_reason="命中关键词：公开招聘、招聘"))
        self.assertLessEqual(r["level"], 30)
        r2 = rules.rule_analyze(_item(
            title="关于2026年德清县农村环境整治行政村整治完成情况的公示",
            summary="公示", category="本地民生", rule_level=22))
        self.assertLessEqual(r2["level"], 30)

    def test_low_value_item_low_score(self):
        r = rules.rule_analyze(_item(title="德清县某某局2025年度部门决算公开", rule_level=20))
        self.assertLess(r["level"], 40)


class LlmParseTest(unittest.TestCase):
    def test_extract_json_forms(self):
        self.assertEqual(llm.extract_json('{"items": []}'), {"items": []})
        fenced = '```json\n{"items":[{"id":"a","level":80}]}\n```'
        self.assertEqual(llm.extract_json(fenced)["items"][0]["id"], "a")
        noisy = '好的，分析如下：\n{"items":[{"id":"a","level":66},]}\n希望有帮助'
        self.assertEqual(llm.extract_json(noisy)["items"][0]["level"], 66)
        arr = llm.extract_json('结果：[{"id":"x","level":50}]')
        self.assertIsInstance(arr, list)
        self.assertIsNone(llm.extract_json("完全不是 JSON"))

    def test_extract_json_repairs_unescaped_quotes(self):
        # 本地模型常见毛病：中文语境里带出未转义的英文引号，整段 JSON 解析失败
        bad = '```json\n{"items":[{"id":"a","decision":"NOTICE","actions":["下载"我德清"APP查看细则"],' \
              '"why":"打开"新大门"后更方便"}]}\n```'
        data = llm.extract_json(bad)
        self.assertIsNotNone(data)
        self.assertEqual(data["items"][0]["actions"][0], '下载"我德清"APP查看细则')
        self.assertEqual(data["items"][0]["why"], '打开"新大门"后更方便')

    def test_ask_batch_retries_truncated_output(self):
        calls = []
        def fake_chat(cfg, msgs, max_tokens=None, **kw):
            calls.append(max_tokens)
            if len(calls) == 1:
                return True, '```json {"items":[{"id":"a","decision":"NO', {"finish_reason": "length"}
            return True, '{"items":[{"id":"a","decision":"NOTICE"}]}', {"finish_reason": "stop"}
        with mock.patch.object(llm, "chat", side_effect=fake_chat):
            first, err = llm._ask_batch({"llm": {}}, [{"id": "a"}], None)
        self.assertIsNotNone(first); self.assertEqual(err, ""); self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1], 3000)

    def test_ask_batch_reports_unparseable_output(self):
        with mock.patch.object(llm, "chat", return_value=(True, "抱歉，我无法给出 JSON", {})):
            first, err = llm._ask_batch({"llm": {}}, [{"id": "a"}], None)
        self.assertIsNone(first)
        self.assertIn("无法解析", err)

    def test_normalize_result(self):
        fb = {"item_id": "i1", "level": 40, "category": "综合", "title": "原标题", "why": "原原因",
              "actions": ["默认行动"], "urgency": "", "deadline": "", "analyzed_by": "rule"}
        raw = {"level": "88", "category": "不存在分类", "title": "", "why": "因为家里有老人小孩",
               "actions": "第一条\n第二条；第三条", "deadline": "请于2027-03-15前完成"}
        r = llm._normalize_result(raw, fb)
        self.assertEqual(r["level"], 88)
        self.assertEqual(r["category"], "综合")
        self.assertEqual(r["title"], "原标题")
        self.assertEqual(len(r["actions"]), 3)
        self.assertEqual(r["deadline"], "2027-03-15")
        self.assertEqual(r["urgency"], "立即处理")
        self.assertEqual(r["analyzed_by"], "llm")
        r2 = llm._normalize_result({"level": 5}, fb)
        self.assertEqual(r2["level"], 5)
        self.assertEqual(r2["actions"], ["默认行动"])
        r3 = llm._normalize_result({"level": 150}, fb)
        self.assertEqual(r3["level"], 100)

    def test_chat_without_key(self):
        ok, msg, meta = llm.chat({"api_key": "", "llm": {"base_url": "x", "model": "m"}}, [])
        self.assertFalse(ok)
        self.assertIn("API Key", msg)


class SignupSourceTest(unittest.TestCase):
    HTML = (
        '<div class="layui-row listCont selectorg"><div class="layui-col-md3 col1">上海</div>'
        '<div class="layui-col-md4 col2 timeW">2026-08-10 09:00 ~ 2026-08-15 17:00</div></div>'
        '<div class="layui-row listCont selectorg"><div class="layui-col-md3 col1">浙江</div>'
        '<div class="layui-col-md4 col2 timeW">2026-08-14 10:00 ~ 2026-08-20 16:00</div>'
        '<div class="layui-col-md4 col2 timeW">2026-08-15 09:00 ~ 2026-08-22 16:00</div>'
        '<div class="layui-col-md1 col2"><a href="javascript:;">进入</a></div></div>'
        '<div class="layui-row listCont selectorg"><div class="layui-col-md3 col1">江苏</div>'
        '<div class="layui-col-md4 col2 timeW">2026-08-12 09:00 ~ 2026-08-18 17:00</div></div>'
    )

    def test_extract_signup_windows(self):
        wins = sources.extract_signup_windows(self.HTML, "浙江")
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0][0], "2026-08-14 10:00")
        self.assertEqual(wins[1][1], "2026-08-22 16:00")
        self.assertEqual(sources.extract_signup_windows(self.HTML, "北京"), [])

    def test_signup_score(self):
        wins = [("2026-08-14 10:00", "2026-08-20 16:00")]
        s, reason, active = sources.signup_score(wins, datetime(2026, 8, 16, 9, 0))
        self.assertTrue(active)
        self.assertGreaterEqual(s, 84)
        self.assertIn("2026-08-20", reason)
        s2, _, active2 = sources.signup_score(wins, datetime(2026, 8, 19, 12, 0))
        self.assertTrue(active2)
        self.assertGreaterEqual(s2, 92)
        s3, _, active3 = sources.signup_score(wins, datetime(2026, 8, 9, 9, 0))
        self.assertFalse(active3)
        self.assertGreaterEqual(s3, 78)   # 5 天后开始
        s4, _, _ = sources.signup_score(wins, datetime(2026, 8, 25, 9, 0))
        self.assertLess(s4, 30)            # 已结束
        s5, _, _ = sources.signup_score(wins, datetime(2026, 7, 1, 9, 0))
        self.assertEqual(s5, 18)

    def test_signup_timezone_dates(self):
        # 过去窗口不会生成日历事件，未来窗口会生成
        old = [("2020-01-01 09:00", "2020-01-10 17:00")]
        s, _, active = sources.signup_score(old, datetime(2026, 1, 1))
        self.assertFalse(active)
        self.assertLess(s, 30)


class HelpersTest(unittest.TestCase):
    def test_clean_url_and_links(self):
        u = sources.clean_url("https://example.com/a?utm_source=x&id=2&from=feed#frag")
        self.assertEqual(u, "https://example.com/a?id=2")
        html_text = '<a href="/a.html" title="标题一">短</a><a href="javascript:;">x</a><a href="http://x.cn/b"> 另一个 链接 </a>'
        links = sources.extract_links(html_text, "https://www.deqing.gov.cn/col/index.html")
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["href"], "https://www.deqing.gov.cn/a.html")
        self.assertEqual(links[0]["title"], "标题一")
        self.assertEqual(links[1]["text"], "另一个 链接")

    def test_make_id_deterministic(self):
        a = sources.make_id("s", "k")
        b = sources.make_id("s", "k")
        c = sources.make_id("s", "k2")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 20)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_and_merge(self):
        cfg = Config(self.path)
        d = cfg.get()
        self.assertEqual(d["llm"]["base_url"], "http://127.0.0.1:8080/v1")
        self.assertEqual(d["llm"]["model"], "qwen4-35b-a3b-ud-iq4_xs")
        self.assertFalse(d["llm"]["verify_ssl"])
        self.assertEqual(d["thresholds"]["notify"], 60)
        self.assertEqual(d["profile"]["location"], "示例省·示例市·示例县")
        self.assertEqual(len(d["profile"]["family"]), 3)
        merged = deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"c": 3}})
        self.assertEqual(merged, {"a": {"b": 1, "c": 3}})

    def test_api_key_masking_and_preserve(self):
        cfg = Config(self.path)
        cfg.update({"api_key": "sk-test-1234567890"})
        self.assertEqual(cfg.get()["api_key"], "sk-test-1234567890")
        pub = cfg.public()
        self.assertEqual(pub["api_key"], MASK)
        self.assertTrue(pub["api_key_configured"])
        self.assertNotIn("sk-test", str(pub))
        # 空值和 MASK 不覆盖真实 key
        cfg.update({"api_key": ""})
        self.assertEqual(cfg.get()["api_key"], "sk-test-1234567890")
        cfg.update({"api_key": MASK})
        self.assertEqual(cfg.get()["api_key"], "sk-test-1234567890")
        # 修改其他设置不影响 key
        cfg.update({"thresholds": {"notify": 70}})
        self.assertEqual(cfg.get()["api_key"], "sk-test-1234567890")
        self.assertEqual(cfg.get()["thresholds"]["notify"], 70)
        # 新实例从文件读取
        cfg2 = Config(self.path)
        self.assertEqual(cfg2.get()["api_key"], "sk-test-1234567890")

    def test_secret_fields_masked(self):
        cfg = Config(self.path)
        cfg.update({"notify": {"serverchan_key": "SCT123456", "email": {"password": "smtp-secret"}}})
        pub = cfg.public()
        self.assertEqual(pub["notify"]["serverchan_key"], MASK)
        self.assertEqual(pub["notify"]["email"]["password"], MASK)
        self.assertTrue(pub["notify"]["serverchan_configured"])
        self.assertTrue(pub["notify"]["email"]["password_configured"])
        # 回写带 MASK 的配置不应覆盖真实密钥
        cfg.update({"notify": {"serverchan_key": MASK, "email": {"password": MASK}}})
        self.assertEqual(cfg.get()["notify"]["serverchan_key"], "SCT123456")
        self.assertEqual(cfg.get()["notify"]["email"]["password"], "smtp-secret")

    def test_normalize_clamps(self):
        cfg = Config(self.path)
        cfg.update({"thresholds": {"notify": 999}, "schedule": {"poll_minutes": 0}})
        d = cfg.get()
        self.assertEqual(d["thresholds"]["notify"], 100)
        self.assertEqual(d["schedule"]["poll_minutes"], 2)


class DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "test.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_items_and_alerts(self):
        it = {"id": "a1", "source": "nmc_alarm", "category": "天气预警", "title": "暴雨橙色预警",
              "url": "https://x/1", "summary": "s", "rule_level": 91, "rule_reason": "r", "payload": {}}
        self.assertTrue(self.db.add_item(it))
        self.assertFalse(self.db.add_item(it))  # 去重
        it2 = dict(it, id="a2", rule_level=30, title="普通信息")
        self.assertTrue(self.db.add_item(it2))
        pend = self.db.pending_items(limit=10)
        self.assertEqual([p["id"] for p in pend], ["a1", "a2"])  # 按 rule_level 降序
        self.assertEqual(self.db.pending_count(), 2)

        aid = self.db.save_alert({
            "item_id": "a1", "source": "nmc_alarm", "category": "天气预警", "title": "暴雨橙色预警",
            "url": "https://x/1", "level": 91, "why": "w", "actions": ["行动1", "行动2"],
            "urgency": "立即处理", "deadline": "", "analyzed_by": "llm", "rule_level": 91,
        })
        self.assertEqual(len(self.db.alerts_to_notify(60)), 1)
        self.assertEqual(len(self.db.alerts_to_notify(95)), 0)
        # 重新分析同一 item：返回相同 id，更新分析结果并重置已读/已通知
        self.db.mark_alert_read(aid, 1)
        self.db.mark_alert_notified(aid)
        aid2 = self.db.save_alert({
            "item_id": "a1", "source": "nmc_alarm", "category": "天气预警",
            "title": "暴雨橙色预警（模型复核）", "url": "https://x/1", "level": 88,
            "why": "w2", "actions": ["新行动"], "urgency": "立即处理", "deadline": "",
            "analyzed_by": "llm", "rule_level": 91,
        })
        self.assertEqual(aid2, aid)
        alerts = self.db.list_alerts(limit=10)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["level"], 88)
        self.assertEqual(alerts[0]["actions"], ["新行动"])
        self.assertEqual(alerts[0]["read"], 0)
        self.assertEqual(alerts[0]["notified"], 0)

        self.db.mark_alert_read(aid, 1)
        self.assertEqual(len(self.db.list_alerts(only_unread=True)), 0)
        self.db.mark_alert_read(aid, 0)
        self.assertEqual(len(self.db.list_alerts(only_unread=True)), 1)
        self.db.mark_alert_notified(aid)
        self.assertEqual(len(self.db.alerts_to_notify(60)), 0)

        # 冷却查询
        self.db.add_notification("desktop", "暴雨橙色预警", "body", True, "", str(aid))
        self.assertEqual(self.db.last_notified_for("nmc_alarm", "天气预警"), 88)
        self.assertIsNone(self.db.last_notified_for("other", "天气预警"))

        self.db.mark_all_read()
        counts = self.db.counts()
        self.assertEqual(counts["alerts_unread"], 0)
        self.assertEqual(counts["alerts_total"], 1)

    def test_requeue_rule_items(self):
        for i in (1, 2, 3):
            self.db.add_item({"id": "r%d" % i, "source": "s", "title": "t%d" % i, "rule_level": 40})
        self.db.save_alert({"item_id": "r1", "source": "s", "category": "综合", "title": "t1",
                            "level": 50, "analyzed_by": "rule", "rule_level": 40})
        self.db.save_alert({"item_id": "r2", "source": "s", "category": "综合", "title": "t2",
                            "level": 50, "analyzed_by": "llm", "rule_level": 40})
        self.db.save_alert({"item_id": "r3", "source": "s", "category": "综合", "title": "t3",
                            "level": 50, "analyzed_by": "rule", "rule_level": 40})
        for i in (1, 2, 3):
            self.db.mark_item("r%d" % i, "analyzed")
        self.assertEqual(self.db.pending_count(), 0)
        n = self.db.requeue_rule_items(days=7)
        self.assertEqual(n, 2)
        self.assertEqual(self.db.pending_count(), 2)
        pending_ids = {p["id"] for p in self.db.pending_items(limit=10)}
        self.assertEqual(pending_ids, {"r1", "r3"})
        # 已由模型分析的不重复排队；没有规则条目时返回 0
        for iid in ("r1", "r3"):
            self.db.save_alert({"item_id": iid, "source": "s", "category": "综合", "title": "t",
                                "level": 50, "analyzed_by": "llm", "rule_level": 40})
            self.db.mark_item(iid, "analyzed")
        self.assertEqual(self.db.requeue_rule_items(days=7), 0)

    def test_email_digest_helpers(self):
        self.db.save_alert({"item_id": "m1", "source": "s", "category": "公共卫生", "title": "高",
                            "level": 80, "analyzed_by": "llm"})
        self.db.save_alert({"item_id": "m2", "source": "s", "category": "综合", "title": "低",
                            "level": 30, "analyzed_by": "llm"})
        self.db.save_alert({"item_id": "brief-2026-01-01", "source": "daily_brief", "category": "每日简报",
                            "title": "简报", "level": 90, "analyzed_by": "system"})
        rows = self.db.alerts_for_email(60)
        self.assertEqual([r["item_id"] for r in rows], ["m1"])
        self.db.mark_alerts_email_sent([rows[0]["id"]])
        self.assertEqual(self.db.alerts_for_email(60), [])
        # 阈值为 20 时包含低分提醒，但每日简报卡片始终排除
        rows2 = self.db.alerts_for_email(20)
        self.assertEqual([r["item_id"] for r in rows2], ["m2"])
        # 重新分析（upsert）后重置 email_sent，可再次进入邮件汇总
        self.db.save_alert({"item_id": "m1", "source": "s", "category": "公共卫生", "title": "高(复核)",
                            "level": 85, "analyzed_by": "llm"})
        rows3 = self.db.alerts_for_email(60)
        self.assertEqual(rows3[0]["item_id"], "m1")
        self.assertEqual(rows3[0]["level"], 85)
        self.assertEqual(rows3[0]["email_sent"], 0)
        self.db.mark_all_alerts_email_sent()
        self.assertEqual(self.db.alerts_for_email(0), [])

    def test_duplicate_helpers_and_actionable(self):
        id1 = self.db.save_alert({"item_id": "d1", "source": "nmc_alarm", "category": "天气预警",
                                  "title": "寒潮预警", "level": 85, "analyzed_by": "llm",
                                  "actions": ["添衣"]})
        id2 = self.db.save_alert({"item_id": "d2", "source": "nmc_weather", "category": "天气预报",
                                  "title": "低温提醒", "level": 80, "analyzed_by": "llm",
                                  "duplicate_of": id1, "actions": ["防冻"]})
        a2 = self.db.get_alert(id2)
        self.assertEqual(a2["duplicate_of"], id1)
        self.assertEqual(a2["read"], 1)       # 重复项直接已读/已通知/已发邮件，不重复打扰
        self.assertEqual(a2["notified"], 1)
        self.assertEqual(a2["email_sent"], 1)
        self.assertEqual([a["item_id"] for a in self.db.alerts_to_notify(60)], ["d1"])
        self.assertEqual([a["item_id"] for a in self.db.alerts_for_email(60)], ["d1"])
        c = self.db.counts()
        self.assertEqual(c["alerts_unread"], 1)
        self.assertEqual(c["alerts_duplicates"], 1)
        self.assertEqual([a["item_id"] for a in self.db.list_alerts(limit=10, exclude_duplicates=True)], ["d1"])
        self.assertEqual(len(self.db.list_alerts(limit=10)), 2)
        self.assertEqual([a["item_id"] for a in self.db.recent_alerts_for_dedup(days=30)], ["d1"])
        self.assertEqual(len(self.db.recent_alerts_for_dedup(days=30, include_duplicates=True)), 2)
        # 可行动筛选：只有带 actions 且非重复、达到分数的条目
        self.db.save_alert({"item_id": "d3", "source": "s", "category": "本地民生",
                            "title": "停水通知", "level": 70, "analyzed_by": "llm", "actions": ["储水"]})
        self.db.save_alert({"item_id": "d4", "source": "s", "category": "本地民生",
                            "title": "普通消息", "level": 70, "analyzed_by": "llm", "actions": []})
        act = self.db.list_alerts(limit=20, only_actionable=True, exclude_duplicates=True, min_level=40)
        self.assertEqual(sorted(a["item_id"] for a in act), ["d1", "d3"])
        # 回填标记重复
        self.db.save_alert({"item_id": "d5", "source": "s", "category": "本地民生",
                            "title": "另一条", "level": 65, "analyzed_by": "llm", "actions": []})
        rows = self.db.recent_alerts_for_dedup(days=30)
        target = [a for a in rows if a["item_id"] == "d1"][0]
        d5 = [a for a in rows if a["item_id"] == "d5"][0]
        self.db.mark_alert_duplicate(d5["id"], target["id"])
        d5b = self.db.get_alert(d5["id"])
        self.assertEqual(d5b["duplicate_of"], target["id"])
        self.assertEqual(d5b["read"], 1)

    def test_events_and_kv(self):
        eid = self.db.add_event("软考报名截止", "2027-03-15", "16:00", "note", "30,14,7,3,1,0", "manual")
        eid2 = self.db.add_event("软考报名截止", "2027-03-15", "17:00", "updated", "30,14,7,3,1,0", "manual")
        self.assertEqual(eid, eid2)
        evs = self.db.list_events()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["time"], "17:00")
        self.assertEqual(evs[0]["note"], "updated")
        self.db.delete_event(eid)
        self.assertEqual(len(self.db.list_events()), 0)
        self.db.set_kv("k1", "v1")
        self.assertEqual(self.db.get_kv("k1"), "v1")
        self.assertEqual(self.db.get_kv("missing", "d"), "d")
        self.assertEqual(self.db.incr_kv("cnt"), 1)
        self.assertEqual(self.db.incr_kv("cnt"), 2)

    def test_source_status(self):
        self.db.source_success("nmc_alarm", "气象预警", 3, 1, 120)
        self.db.source_failure("nmc_alarm", "气象预警", "timeout", 5000)
        rows = self.db.list_sources()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_error"], "timeout")
        self.assertEqual(rows[0]["error_count"], 1)
        self.assertEqual(rows[0]["last_new"], 1)

    def test_run_log(self):
        rid = self.db.start_run()
        self.db.finish_run(rid, 5, 2, 1, "ok")
        runs = self.db.last_runs(5)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["items_new"], 5)


class NotifyAndSilentTest(unittest.TestCase):
    def test_format_alert(self):
        title, body = format_alert({
            "title": "暴雨橙色预警", "level": 91, "why": "老人小孩需要注意",
            "actions": ["避开隧道", "停到高处"], "url": "https://x/1",
            "source": "nmc_alarm", "category": "天气预警", "deadline": "2026-07-01",
        })
        self.assertIn("91", title)
        self.assertIn("暴雨橙色预警", title)
        self.assertIn("避开隧道", body)
        self.assertIn("停到高处", body)
        self.assertIn("https://x/1", body)
        self.assertIn("2026-07-01", body)

    def test_format_email_digest(self):
        from app.notify import format_email_digest
        cfg = {"notify": {"email": {"digest_hours": 4}}, "web": {"host": "127.0.0.1", "port": 8765}}
        title, body = format_email_digest([{
            "title": "暴雨橙色预警", "level": 91, "category": "天气预警", "why": "老人小孩注意安全",
            "actions": ["避开隧道", "停到高处"], "url": "https://x/1", "source": "nmc_alarm",
            "analyzed_by": "llm", "deadline": "2026-07-01", "urgency": "立即处理",
        }], cfg)
        self.assertIn("1 条重点提醒", title)
        self.assertIn("暴雨橙色预警", body)
        self.assertIn("避开隧道", body)
        self.assertIn("停到高处", body)
        self.assertIn("https://x/1", body)
        self.assertIn("每 4 小时", body)
        self.assertIn("http://127.0.0.1:8765/", body)

    def test_is_silent(self):
        cfg = {"thresholds": {"silent_start": "23:00", "silent_end": "07:00"}}
        self.assertTrue(is_silent(datetime(2026, 1, 1, 23, 30), cfg))
        self.assertTrue(is_silent(datetime(2026, 1, 1, 0, 10), cfg))
        self.assertTrue(is_silent(datetime(2026, 1, 1, 6, 59), cfg))
        self.assertFalse(is_silent(datetime(2026, 1, 1, 7, 0), cfg))
        self.assertFalse(is_silent(datetime(2026, 1, 1, 14, 0), cfg))
        self.assertFalse(is_silent(datetime(2026, 1, 1, 22, 59), cfg))
        cfg_night = {"thresholds": {"silent_start": "23:00", "silent_end": "23:00"}}
        self.assertFalse(is_silent(datetime(2026, 1, 1, 23, 0), cfg_night))


class EmailDigestSchedulerTest(unittest.TestCase):
    class FakeCfg:
        def __init__(self, cfg):
            self._cfg = cfg

        def plain(self):
            return copy.deepcopy(self._cfg)

        def get(self):
            return copy.deepcopy(self._cfg)

    class FakeNotifier:
        def __init__(self):
            self.calls = []
            self.ok = True

        def send_email_digest(self, alerts, cfg):
            self.calls.append([a["item_id"] for a in alerts])
            return self.ok, "", "subject"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = {
            "thresholds": {"notify": 60},
            "notify": {"email": {
                "enabled": True, "smtp_host": "smtp.example.com", "to": "you@example.com",
                "password": "authcode", "digest_hours": 4, "min_level": 60, "digest_mode": True,
            }},
        }
        self.fc = self.FakeCfg(self.cfg)
        self.notifier = self.FakeNotifier()
        self.sched = Scheduler(self.fc, self.db, self.notifier)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _alert(self, iid, level=75):
        self.db.save_alert({"item_id": iid, "source": "s", "category": "综合", "title": iid,
                            "level": level, "analyzed_by": "llm"})

    def test_digest_flow(self):
        self.db.save_alert({"item_id": "old", "source": "s", "category": "综合", "title": "old",
                            "level": 80, "analyzed_by": "llm"})
        # 未配置密码 → 不做事
        self.cfg["notify"]["email"]["password"] = ""
        self.sched.check_email_digest()
        self.assertEqual(self.notifier.calls, [])
        self.cfg["notify"]["email"]["password"] = "authcode"
        # 首次启用：初始化，把存量标记已发，不补发
        self.sched.check_email_digest()
        self.assertEqual(self.notifier.calls, [])
        self.assertEqual(self.db.alerts_for_email(60), [])
        # 新的重点信息（距上次发送无记录）→ 立即汇总一封；低分不进邮件
        self._alert("n1", 80)
        self._alert("low", 30)
        self.sched.check_email_digest()
        self.assertEqual(self.notifier.calls, [["n1"]])
        self.assertEqual(self.db.alerts_for_email(60), [])
        # 4 小时内又来一条重点 → 不立即发
        self._alert("n2", 70)
        self.sched.check_email_digest()
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertEqual(len(self.db.alerts_for_email(60)), 1)
        # 超过 4 小时窗口 → 合并发送
        self.db.set_kv("email_digest_last_ts", str(time.time() - 4 * 3600 - 10))
        self._alert("n3", 66)
        self.sched.check_email_digest()
        self.assertEqual(len(self.notifier.calls), 2)
        self.assertEqual(sorted(self.notifier.calls[1]), ["n2", "n3"])
        # 没有新的重点信息 → 到点也不发
        self.sched.check_email_digest()
        self.assertEqual(len(self.notifier.calls), 2)
        # 发送失败：不标记已发，约 10 分钟后重试
        self.notifier.ok = False
        self._alert("n4", 88)
        self.db.set_kv("email_digest_last_ts", str(time.time() - 4 * 3600 - 10))
        self.sched.check_email_digest()
        self.assertEqual(len(self.notifier.calls), 3)
        self.assertEqual(len(self.db.alerts_for_email(60)), 1)
        last = float(self.db.get_kv("email_digest_last_ts"))
        next_at = last + 4 * 3600
        self.assertGreater(next_at, time.time() + 300)  # 约 10 分钟后才会重试
        self.assertLess(next_at, time.time() + 900)
        # 重试成功
        self.notifier.ok = True
        self.db.set_kv("email_digest_last_ts", str(time.time() - 4 * 3600 - 10))
        self.sched.check_email_digest()
        self.assertEqual(self.notifier.calls[-1], ["n4"])
        self.assertEqual(self.db.alerts_for_email(60), [])

    def test_llm_status_persistence(self):
        self.sched.note_llm_ok()
        self.assertEqual(self.sched.llm_ok, True)
        self.assertTrue(self.sched.llm_last_ok_at)
        self.assertEqual(self.db.get_kv("llm_last_ok_at"), self.sched.llm_last_ok_at)
        # 重启（新 Scheduler 实例）后恢复最近成功时间与错误
        s2 = Scheduler(self.fc, self.db, self.notifier)
        self.assertEqual(s2.llm_last_ok_at, self.sched.llm_last_ok_at)
        self.assertEqual(s2.llm_last_error, "")
        s2.note_llm_error("HTTP 401")
        self.assertEqual(s2.llm_ok, False)
        s3 = Scheduler(self.fc, self.db, self.notifier)
        self.assertEqual(s3.llm_last_error, "HTTP 401")
        self.assertEqual(s3.llm_last_ok_at, self.sched.llm_last_ok_at)


class PrescreenTest(unittest.TestCase):
    """预筛与每日额度：不是所有信息都调用大模型。"""

    class FakeCfg:
        def __init__(self, cfg):
            self._cfg = cfg

        def plain(self):
            return copy.deepcopy(self._cfg)

        def get(self):
            return copy.deepcopy(self._cfg)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = {
            "api_key": "test-key",
            "thresholds": {"notify": 60},
            "sources": {},
            "llm": {"enabled": True, "max_per_loop": 20, "batch_size": 5, "max_tokens": 2600,
                    "prescreen_min_level": 50, "daily_budget": 120},
        }
        self.sched = scheduler_mod.Scheduler(self.FakeCfg(self.cfg), self.db, object())

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _add(self, iid, rule_level, source="_test"):
        self.db.add_item({"id": iid, "source": source, "category": "本地民生", "title": "标题 " + iid,
                          "summary": "摘要 " + iid, "rule_level": rule_level, "rule_reason": "", "payload": {}})

    @staticmethod
    def _fake_llm(calls):
        def fake_analyze(cfg, items, fallbacks, recent=None):
            calls.append([it["id"] for it in items])
            out = []
            for it, fb in zip(items, fallbacks):
                r = dict(fb)
                r["analyzed_by"] = "llm"
                r["why"] = "模型分析"
                out.append(r)
            return out, ""
        return fake_analyze

    def test_prescreen_skips_low_value_items(self):
        self._add("high", 72)
        self._add("low", 22)
        self._add("mid", 49)
        self._add("hot", 48, source="hot_boards")     # 热搜类门槛 45：强信号才送模型
        self._add("hotlow", 28, source="hot_boards")  # 弱热搜不送模型（省算力）
        self._add("signup", 18, source="ruankao_signup")
        calls = []
        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=self._fake_llm(calls)):
            self.sched.process_pending()
        sent = [i for batch in calls for i in batch]
        self.assertEqual(sorted(sent), ["high", "hot"])
        self.assertEqual(self.db.pending_count(), 0)
        alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=50)}
        self.assertEqual(alerts["high"]["analyzed_by"], "llm")
        self.assertEqual(alerts["hot"]["analyzed_by"], "llm")
        self.assertEqual(alerts["low"]["analyzed_by"], "rule_prescreen")
        self.assertEqual(alerts["mid"]["analyzed_by"], "rule_prescreen")
        self.assertEqual(alerts["hotlow"]["analyzed_by"], "rule_prescreen")
        self.assertEqual(alerts["signup"]["analyzed_by"], "rule_prescreen")

    def test_prescreen_force_llm_when_requeued(self):
        self._add("low", 15)  # 低于 huzhou_gov 权威源门槛（20）→ 规则预筛
        calls = []
        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=self._fake_llm(calls)):
            self.sched.process_pending()           # 预筛：不调用模型
            self.assertEqual(calls, [])
            alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=10)}
            self.assertEqual(alerts["low"]["analyzed_by"], "rule_prescreen")
            # “用模型重新分析最近 7 天”：强制送模型，忽略预筛阈值
            self.assertEqual(self.db.requeue_rule_items(days=7), 1)
            self.sched.process_pending()
        self.assertEqual(calls, [["low"]])
        alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=10)}
        self.assertEqual(alerts["low"]["analyzed_by"], "llm")

    def test_daily_budget_limits_llm(self):
        self.cfg["llm"]["daily_budget"] = 3
        self.cfg["llm"]["batch_size"] = 2
        for i in range(5):
            self._add("h%d" % i, 70 + i)
        calls = []
        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=self._fake_llm(calls)):
            self.sched.process_pending()
        sent = [i for batch in calls for i in batch]
        self.assertEqual(len(sent), 3)             # 只用掉 3 条每日额度
        self.assertEqual(calls[0], ["h4", "h3"])   # 按 rule_level 降序
        alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=20)}
        self.assertEqual(alerts["h2"]["analyzed_by"], "llm")
        self.assertEqual(alerts["h1"]["analyzed_by"], "rule_budget")
        self.assertEqual(alerts["h0"]["analyzed_by"], "rule_budget")
        self.assertEqual(self.db.get_kv("llm_budget_used"), "3")
        self.assertEqual(self.db.pending_count(), 0)

    def test_prescreen_zero_sends_all(self):
        self.cfg["llm"]["prescreen_min_level"] = 0
        self._add("low", 5)
        calls = []
        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=self._fake_llm(calls)):
            self.sched.process_pending()
        self.assertEqual(calls, [["low"]])

    def test_prescreen_level_capped(self):
        self.db.add_item({"id": "x1", "source": "_test", "category": "综合",
                          "title": "浙江省教育考试院官网",
                          "summary": "提供普通高校招生考试、教师资格考试、自学考试、成绩查询、报名入口等信息",
                          "rule_level": 20, "rule_reason": "", "payload": {}})
        with mock.patch.object(scheduler_mod.llm, "analyze_batch",
                               side_effect=AssertionError("不应调用模型")):
            self.sched.process_pending()
        alerts = {x["item_id"]: x for x in self.db.list_alerts(limit=10)}
        self.assertEqual(alerts["x1"]["analyzed_by"], "rule_prescreen")
        self.assertLessEqual(alerts["x1"]["level"], 20)

    def test_llm_dup_of_and_rule_fallback_mark_duplicate(self):
        old_id = self.db.save_alert({"item_id": "old", "source": "nmc_alarm", "category": "天气预警",
                                     "title": "今晚德清最低-5℃，冰冻预警", "level": 88,
                                     "analyzed_by": "llm", "actions": ["防寒"]})
        self._add("n1", 70, source="nmc_weather")

        def fake_analyze(cfg, items, fallbacks, recent=None):
            out = []
            for it, fb in zip(items, fallbacks):
                r = dict(fb)
                r.update({"analyzed_by": "llm", "level": 82, "title": "德清12月27日道路结冰提醒",
                          "category": "天气预报", "dup_of": old_id})
                out.append(r)
            return out, ""

        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=fake_analyze):
            self.sched.process_pending()
        alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=20)}
        self.assertEqual(alerts["n1"]["duplicate_of"], old_id)
        self.assertEqual(alerts["n1"]["read"], 1)
        self.assertEqual(self.db.counts()["alerts_unread"], 1)
        # 模型没给 dup_of 时规则兜底（同为寒冷主题）
        self._add("n2", 70, source="nmc_weather")

        def fake_analyze2(cfg, items, fallbacks, recent=None):
            out = []
            for it, fb in zip(items, fallbacks):
                r = dict(fb)
                r.update({"analyzed_by": "llm", "level": 80, "title": "明天德清最低-4℃，道路易结冰",
                          "category": "天气预报", "dup_of": 0})
                out.append(r)
            return out, ""

        with mock.patch.object(scheduler_mod.llm, "analyze_batch", side_effect=fake_analyze2):
            self.sched.process_pending()
        alerts = {a["item_id"]: a for a in self.db.list_alerts(limit=20)}
        self.assertEqual(alerts["n2"]["duplicate_of"], old_id)

    def test_backfill_duplicates(self):
        a = self.db.save_alert({"item_id": "w1", "source": "nmc_alarm", "category": "天气预警",
                                "title": "德清低温橙色预警", "level": 88, "analyzed_by": "llm"})
        b = self.db.save_alert({"item_id": "w2", "source": "nmc_weather", "category": "天气预报",
                                "title": "明天德清最低-3℃道路结冰", "level": 72, "analyzed_by": "llm"})
        c = self.db.save_alert({"item_id": "w3", "source": "nmc_alarm", "category": "天气预警",
                                "title": "德清再发低温黄色预警", "level": 62, "analyzed_by": "llm"})
        j = self.db.save_alert({"item_id": "j1", "source": "huzhou_hrss", "category": "教师招聘",
                                "title": "湖州市教育局公开招聘英语教师公告", "level": 80, "analyzed_by": "llm"})
        newly = self.sched.backfill_duplicates()
        self.assertEqual(newly, 2)
        self.assertEqual(self.db.get_alert(b)["duplicate_of"], a)
        self.assertEqual(self.db.get_alert(c)["duplicate_of"], a)
        self.assertEqual(self.db.get_alert(j)["duplicate_of"], 0)
        self.assertEqual(self.db.counts()["alerts_unread"], 2)  # w1 + j1

    def test_config_prescreen_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(os.path.join(d, "config.json"))
            self.assertEqual(cfg.get()["llm"]["prescreen_min_level"], 50)
            self.assertEqual(cfg.get()["llm"]["daily_budget"], 120)
            cfg.update({"llm": {"prescreen_min_level": 200, "daily_budget": 1}})
            self.assertEqual(cfg.get()["llm"]["prescreen_min_level"], 100)
            self.assertEqual(cfg.get()["llm"]["daily_budget"], 10)
            # 拓宽后的默认信息源 / 搜索词
            self.assertIn("hzhr", cfg.get()["sources"])
            self.assertIn("wjw_hz", cfg.get()["sources"])
            self.assertGreaterEqual(len(cfg.get()["search_queries"]), 20)
            self.assertEqual(cfg.get()["schedule"]["search_queries_per_loop"], 4)
            self.assertIn("hzhr", sources.SOURCE_FUNCS)
            self.assertIn("wjw_hz", sources.SOURCE_FUNCS)


class DedupRulesTest(unittest.TestCase):
    def test_title_similarity_and_topic(self):
        self.assertGreater(rules.title_similarity("德清12月26日最低气温-5℃冰冻天气",
                                                  "德清未来3天持续冰冻天气，今日最低-5℃"), 0.2)
        self.assertEqual(rules.weather_topic_key("德清道路结冰预警"), "weather_cold")
        self.assertEqual(rules.weather_topic_key("明天最低-3℃，道路易结冰"), "weather_cold")
        self.assertEqual(rules.weather_topic_key("暴雨橙色预警"), "weather_rain")
        self.assertEqual(rules.topic_key("公共卫生", "全国流感监测周报（第50周）"), "health_flu")
        self.assertEqual(rules.topic_key("软考", "2027年上半年软考报名通知"), "ruankao_signup")
        self.assertEqual(rules.topic_key("软考", "2026年下半年软考成绩查询通知"), "ruankao_score")

    def test_weather_duplicate_and_upgrade(self):
        recent = [{"id": 10, "title": "今晚德清最低-5℃，冰冻预警", "category": "天气预警",
                   "level": 88, "source": "nmc_alarm"}]
        m = rules.find_duplicate("德清12-27晴，最低-3℃道路结冰提醒", "天气预报", 68, recent, "nmc_weather")
        self.assertIsNotNone(m)
        self.assertEqual(m["id"], 10)
        # 同主题但级别大幅升级（+10 及以上）→ 允许再次提醒
        self.assertIsNone(rules.find_duplicate("德清发布寒冷橙色预警信号", "天气预警", 98, recent, "nmc_alarm"))

    def test_different_topics_and_jobs_not_duplicate(self):
        recent = [{"id": 11, "title": "暴雨橙色预警", "category": "天气预警",
                   "level": 90, "source": "nmc_alarm"}]
        self.assertIsNone(rules.find_duplicate("德清未来3天晴，最低-3℃", "天气预报", 68, recent, "nmc_weather"))
        recent_job = [{"id": 12, "title": "德清县教育局公开招聘英语教师公告", "category": "教师招聘",
                       "level": 84, "source": "deqing_gov"}]
        # 不同区县的教师招聘公告不是同一条信息
        self.assertIsNone(rules.find_duplicate("湖州市教育局公开招聘英语教师公告", "教师招聘", 80,
                                               recent_job, "huzhou_hrss"))
        # 同一公告的转载/前缀版本 → 重复
        self.assertIsNotNone(rules.find_duplicate("【转发】德清县教育局公开招聘英语教师公告", "教师招聘",
                                                  80, recent_job, "hzhr"))

    def test_health_weekly_duplicate(self):
        recent = [{"id": 13, "title": "中国流感监测周报（第50周）", "category": "公共卫生",
                   "level": 62, "source": "chinacdc"}]
        m = rules.find_duplicate("中国流感监测周报（第51周）", "公共卫生", 60, recent, "chinacdc")
        self.assertIsNotNone(m)


class NewFixesTest(unittest.TestCase):
    def test_weather_sentinel_helpers(self):
        self.assertIsNone(sources._num("9999"))
        self.assertIsNone(sources._num("-9999"))
        self.assertEqual(sources._num("12.5"), 12.5)
        self.assertEqual(sources._clean_weather("9999"), "")
        self.assertEqual(sources._clean_weather("99999999"), "")
        self.assertEqual(sources._clean_weather("晴"), "晴")
        self.assertEqual(sources._temp_text(None, 4), "4℃")
        self.assertEqual(sources._temp_text(-3, 9), "-3~9℃")
        self.assertEqual(sources._temp_text(None, None), "")

    def test_date_helpers(self):
        from datetime import date, timedelta
        self.assertEqual(sources._parse_date_any("2026-12-21"), date(2026, 12, 21))
        self.assertEqual(sources._parse_date_any("2026年3月5日"), date(2026, 3, 5))
        self.assertEqual(sources._parse_date_any("2026/12/21 10:00"), date(2026, 12, 21))
        self.assertIsNone(sources._parse_date_any("无日期"))
        old = date.today() - timedelta(days=45)
        new = date.today() - timedelta(days=5)
        self.assertTrue(sources._is_too_old(old, 30))
        self.assertFalse(sources._is_too_old(new, 30))
        self.assertFalse(sources._is_too_old(None, 30))
        self.assertEqual(sources._max_age_days({}), 30)
        self.assertEqual(sources._max_age_days({"filters": {"max_age_days": 12}}), 12)

    def test_jcms_entries_with_dates(self):
        frag = (
            '<ul><li><a title="德清县教育局公开招聘英语教师公告" target="_blank" href="/col/col1/art/2026/art_x.html">'
            '德清县教育局公开招聘英语教师公告</a> <b>2026-12-20</b></li>'
            '<li><a href="/col/col1/art/2025/art_y.html">旧公告标题测试</a><span class="fr">2025-01-05</span></li></ul>'
        )
        entries = sources._list_entries_with_dates(frag, "https://www.deqing.gov.cn")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["text"], "德清县教育局公开招聘英语教师公告")
        self.assertEqual(entries[0]["href"], "https://www.deqing.gov.cn/col/col1/art/2026/art_x.html")
        from datetime import date
        self.assertEqual(entries[0]["date"], date(2026, 12, 20))
        self.assertEqual(entries[1]["date"], date(2025, 1, 5))

    def test_hot_keyword_filter(self):
        self.assertTrue(sources._hot_keyword_filter("浙江多地发布暴雨橙色预警")[0])
        self.assertTrue(sources._hot_keyword_filter("年末寒潮即将登场")[0])
        self.assertTrue(sources._hot_keyword_filter("杭州某医院提醒：流感高发")[0])
        self.assertTrue(sources._hot_keyword_filter("德清寒潮蓝色预警")[0])
        self.assertFalse(sources._hot_keyword_filter("某明星演唱会门票秒空")[0])
        self.assertFalse(sources._hot_keyword_filter("湖南医保难题可直接找局长说")[0])
        self.assertFalse(sources._hot_keyword_filter("冬至")[0])
        # 热榜噪声（社会/娱乐/体育/国外）直接排除，不浪费模型算力
        self.assertFalse(sources._hot_keyword_filter("22岁乡镇女教师厕所烧炭身亡")[0])
        self.assertFalse(sources._hot_keyword_filter("巴拉圭暴雨洪水致31人死亡")[0])
        self.assertFalse(sources._hot_keyword_filter("张之臻经纪人忘记报名澳网资格赛")[0])
        self.assertFalse(sources._hot_keyword_filter("律师解读在编教师脱岗直播卖玉")[0])

    def test_bing_keep_filter(self):
        self.assertFalse(sources._bing_keep("浙江省教育考试院官网", "浙江省教育考试院官网提供招生考试信息"))
        self.assertFalse(sources._bing_keep("湖州师范大学-Huzhou Normal University", ""))
        self.assertFalse(sources._bing_keep("湖州地图_湖州高清地图", ""))
        self.assertFalse(sources._bing_keep("2026年度计算机技术与软件专业技术资格（水平）考试报考指引", "报考指引"))
        self.assertTrue(sources._bing_keep("2027年上半年软考报名时间公布", "浙江软考报名通知"))
        self.assertTrue(sources._bing_keep("德清县气象台发布暴雨橙色预警", ""))
        self.assertTrue(sources._bing_keep("关于2026年德清县教师招聘公告", ""))

    def test_stale_year_and_half_year_cap(self):
        r = rules.rule_analyze(_item(title="2025年湖州市教师招聘公告", summary="教师招聘 公开招聘 教师",
                                     category="教师招聘", rule_level=80, rule_reason="教师招聘"))
        self.assertLessEqual(r["level"], 25)
        from datetime import date
        if date.today().month >= 7:
            r2 = rules.rule_analyze(_item(title="关于2026年上半年计算机软件资格考试合格标准的通告",
                                          summary="合格标准", category="软考", rule_level=70))
            self.assertLessEqual(r2["level"], 25)
        # 未来年份的公告不降分
        r3 = rules.rule_analyze(_item(title="2027年湖州市公开招聘教师公告", summary="教师招聘 公开招聘 英语教师",
                                      category="教师招聘", rule_level=80, rule_reason="教师招聘"))
        self.assertGreaterEqual(r3["level"], 60)

    def test_config_filters_and_thinking_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(os.path.join(d, "config.json"))
            self.assertEqual(cfg.get()["filters"]["max_age_days"], 30)
            self.assertTrue(cfg.get()["llm"]["disable_thinking"])
            cfg.update({"filters": {"max_age_days": 999}})
            self.assertEqual(cfg.get()["filters"]["max_age_days"], 365)
            cfg.update({"filters": {"max_age_days": 0}})
            self.assertEqual(cfg.get()["filters"]["max_age_days"], 1)
            self.assertIn("weibo_hot", cfg.get()["sources"])
            self.assertIn("hot_boards", cfg.get()["sources"])

    def test_system_prompt_expiry_rules(self):
        from datetime import date, timedelta
        cfg = Config(os.path.join(tempfile.gettempdir(), "nonexistent_alert_cfg.json")).plain()
        cfg["filters"] = {"max_age_days": 30}
        sp = llm.build_system_prompt(cfg)
        self.assertIn(date.today().isoformat(), sp)
        self.assertIn((date.today() - timedelta(days=30)).isoformat(), sp)
        self.assertIn("过期", sp)
        self.assertIn("微博热搜", sp)
        self.assertIn("德清县", sp)

    def test_analyze_batch_retries_missing_items(self):
        from unittest import mock
        cfg = {"api_key": "x", "profile": {}, "filters": {"max_age_days": 30}, "llm": {"max_tokens": 2600}}
        items = [
            {"id": "a", "source": "s", "title": "标题一", "summary": "内容一", "category": "综合",
             "rule_level": 50, "rule_reason": ""},
            {"id": "b", "source": "s", "title": "标题二", "summary": "内容二", "category": "综合",
             "rule_level": 40, "rule_reason": ""},
        ]
        fallbacks = [llm._normalize_result({}, dict(it, item_id=it["id"], level=it["rule_level"],
                                                    category="综合", title=it["title"], why="r",
                                                    actions=["默认"], urgency="", deadline="",
                                                    analyzed_by="rule")) for it in items]
        first = json.dumps({"items": [{"id": "a", "level": 80, "category": "综合", "title": "A",
                                       "why": "w", "actions": ["x"]}]})
        second = json.dumps({"items": [{"id": "b", "level": 55, "category": "综合", "title": "B",
                                        "why": "w", "actions": ["y"]}]})
        with mock.patch.object(llm, "chat", side_effect=[
                (True, first, {}), (True, second, {})]) as m:
            res, err = llm.analyze_batch(cfg, items, fallbacks)
        self.assertEqual(err, "")
        self.assertEqual(m.call_count, 2)
        self.assertEqual([r["analyzed_by"] for r in res], ["llm", "llm"])
        self.assertEqual([r["level"] for r in res], [80, 55])

    def test_normalize_dup_of_and_user_prompt_recent(self):
        fb = {"item_id": "i1", "level": 40, "category": "综合", "title": "原标题", "why": "r",
              "actions": ["a"], "urgency": "", "deadline": "", "analyzed_by": "rule"}
        self.assertEqual(llm._normalize_result({"level": 80, "dup_of": 12}, fb)["dup_of"], 12)
        self.assertEqual(llm._normalize_result({"level": 80, "dup_of": "ref_id 15"}, fb)["dup_of"], 15)
        self.assertEqual(llm._normalize_result({"level": 80, "dup_of": None}, fb)["dup_of"], 0)
        self.assertEqual(llm._normalize_result({"level": 80, "dup_of": "null"}, fb)["dup_of"], 0)
        cfg = {"profile": {}, "filters": {"max_age_days": 30}, "llm": {"max_tokens": 2600}}
        items = [{"id": "a", "title": "T", "summary": "S", "category": "综合"}]
        recent = [{"id": 77, "created_at": "2026-12-20 10:00:00", "category": "天气预警",
                   "title": "低温预警", "level": 88}]
        up = llm.build_user_prompt(cfg, items, recent)
        self.assertIn("ref_id=77", up)
        self.assertIn("dup_of", up)
        self.assertIn("dup_of", llm.build_system_prompt(cfg))

    def test_split_message(self):
        c, r, f = llm._split_message({"choices": [{"finish_reason": "stop",
                                                   "message": {"content": "OK"}}]})
        self.assertEqual((c, f), ("OK", "stop"))
        c, r, f = llm._split_message({"choices": [{"finish_reason": "stop",
                                                   "message": {"content": "", "reasoning_content": "思考"}}]})
        self.assertEqual((c, r), ("", "思考"))
        c, r, f = llm._split_message({"choices": [{"finish_reason": "length",
                                                   "message": {"content": "", "reasoning_content": "被打断"}}]})
        self.assertEqual(f, "length")


if __name__ == "__main__":
    unittest.main(verbosity=2)
