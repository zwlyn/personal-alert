# -*- coding: utf-8 -*-
"""推送纪律回归测试：宁缺毋滥、不重复、没有新信息就不推，同时保持后台观察。"""
import copy
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from app import llm, policy, rules, scheduler
from app.config import DEFAULT_CONFIG
from app.db import DB

TODAY = date.today()


def _cfg():
    c = copy.deepcopy(DEFAULT_CONFIG)
    c["api_key"] = "test"
    c["profile"]["location"] = "浙江省湖州市德清县"
    c["schedule"]["pause_analyze_start"] = ""
    c["schedule"]["pause_analyze_end"] = ""
    c["thresholds"]["silent_start"] = "00:00"
    c["thresholds"]["silent_end"] = "00:00"
    c["thresholds"]["daily_brief"] = "00:00"
    c["notify"]["email"].update(enabled=True, smtp_host="fake", password="fake",
                                to="x@example.test", knowledge_time="00:00",
                                knowledge_limit=3, digest_mode=True)
    return c


class _Cfg:
    def __init__(self, data):
        self.data = data

    def plain(self):
        return self.data


class PushDisciplineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = _cfg()
        self.notify = mock.Mock()
        self.notify.send_email_digest.return_value = (True, "", "subject")
        self.notify.dispatch.return_value = {"email": {"ok": True}}
        self.s = scheduler.Scheduler(_Cfg(self.cfg), self.db, self.notify)
        self.db.set_kv("email_digest_init", "1")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _row(self, item_id):
        rows = self.db._q("SELECT id FROM alerts WHERE item_id=?", (item_id,))
        return self.db.get_alert(rows[0]["id"]) if rows else None

    def _digest(self, iid, title, why="", category="综合", source="news_rss",
                email_sent=0, event_key=None, **kw):
        aid = self.db.save_alert({
            "item_id": iid, "source": source, "category": category, "title": title,
            "why": why, "level": 45, "decision": "DIGEST",
            "event_key": event_key if event_key is not None else "k-" + iid,
            "event_revision": "r", "analyzed_by": "llm", **kw,
        })
        if email_sent:
            self.db.mark_alerts_email_sent([aid])
        return aid

    # ---------- 每日精选：只推个人相关、热门重要的，排噪、去重、没内容不发 ----------
    def test_digest_quality_filter_ranking_and_once_per_day(self):
        self._digest("noise", "阿加莎·克里斯蒂作品今起进入中国大陆公版领域", "文学公版")
        self._digest("scam", "岁末年初退税补贴类诈骗高发 警方紧急提醒", "冒充税务人员骗取退税", "安全反诈")
        self._digest("ios", "苹果发布 iOS 安全更新 修复高危漏洞", "手机系统安全补丁", "科技与认知")
        self._digest("phone", "手机系统安全更新：修复短信解析远程代码执行漏洞", "安卓手机漏洞", "科技与认知")
        self.s.check_knowledge_email(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count, 1)
        sent = self.notify.send_email_digest.call_args.args[0]
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[0]["item_id"], "scam")       # 安全反诈分数最高排第一
        self.assertNotIn("noise", [a["item_id"] for a in sent])
        self.assertEqual(self.db.get_kv("knowledge_email_date"), TODAY.strftime("%Y-%m-%d"))
        # 当天第二次检查不重复发
        self.s.check_knowledge_email(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count, 1)

    def test_digest_not_sent_when_only_noise_or_nothing(self):
        self._digest("noise", "阿加莎·克里斯蒂作品今起进入中国大陆公版领域", "文学")
        self.s.check_knowledge_email(self.cfg)
        self.notify.send_email_digest.assert_not_called()
        # 即使只有噪声也不发送“空精选”，且当天只判定一次
        self.assertEqual(self.db.knowledge_for_email(limit=10)[0]["item_id"], "noise")
        self.assertEqual(self.db.get_kv("knowledge_email_date"), TODAY.strftime("%Y-%m-%d"))

    def test_digest_dedupes_against_recently_sent_topic(self):
        self._digest("old", "岁末年初退税补贴类诈骗高发 警方紧急提醒", "冒充税务", "安全反诈",
                     email_sent=1)
        self._digest("new", "岁末年初退税补贴类诈骗高发 警方紧急提醒", "同样内容换个链接", "安全反诈")
        self.s.check_knowledge_email(self.cfg)
        self.notify.send_email_digest.assert_not_called()
        self.assertEqual(self._row("new")["email_sent"], 0)

    # ---------- V2 语义去重：模型 dup_of + 精选标题相似兜底 ----------
    def test_model_dup_of_marks_duplicate(self):
        it1 = {"id": "d1", "source": "news_rss", "title": "苹果发布 iOS 安全更新修复高危漏洞",
               "summary": "", "article_text": "", "url": "https://www.ithome.com/a.html",
               "published": TODAY.isoformat(), "category": "科技与认知", "rule_level": 70,
               "payload": "{}"}
        res1 = {"item_id": "d1", "decision": "DIGEST", "level": 45, "category": "科技与认知",
                "title": "苹果发布 iOS 安全更新修复高危漏洞", "why": "手机系统安全补丁",
                "actions": [], "urgency": "", "deadline": "", "analyzed_by": "llm",
                "event_key": "k1", "event_revision": "r1", "event": {}, "evidence": "",
                "dup_of": 0, "raw_level": 52}
        self.s._save_results([it1], [res1], self.cfg, recent=[])
        old = self._row("d1")
        self.assertEqual(old["duplicate_of"], 0)
        recent = self.db.recent_alerts_for_dedup(days=30, limit=50)
        it2 = dict(it1, id="d2", title="苹果紧急推送 iOS 新版本修复同批高危漏洞")
        res2 = dict(res1, item_id="d2", event_key="k2", event_revision="r2", dup_of=old["id"],
                    title="苹果发布 iOS 安全更新修复高危漏洞")
        self.s._save_results([it2], [res2], self.cfg, recent=recent)
        dup = self._row("d2")
        self.assertEqual(dup["duplicate_of"], old["id"])
        self.assertEqual([a["item_id"] for a in self.db.knowledge_for_email(limit=10)], ["d1"])

    def test_digest_title_similarity_fallback_dedupes(self):
        it = {"id": "x1", "source": "news_rss", "title": "岁末年初退税补贴类诈骗高发 警方紧急提醒",
              "summary": "", "article_text": "", "url": "https://news.qq.com/a.html",
              "published": TODAY.isoformat(), "category": "安全反诈", "rule_level": 70,
              "payload": "{}"}
        base = {"item_id": "x1", "decision": "DIGEST", "level": 45, "category": "安全反诈",
                "title": "岁末年初退税补贴类诈骗高发 警方紧急提醒", "why": "冒充税务", "actions": [],
                "urgency": "", "deadline": "", "analyzed_by": "llm", "event_key": "kx1",
                "event_revision": "r1", "event": {}, "evidence": "", "dup_of": 0, "raw_level": 55}
        self.s._save_results([it], [base], self.cfg, recent=[])
        old = self._row("x1")
        recent = self.db.recent_alerts_for_dedup(days=30, limit=50)
        it2 = dict(it, id="x2")
        res2 = dict(base, item_id="x2", event_key="kx2", event_revision="r2")
        self.s._save_results([it2], [res2], self.cfg, recent=recent)
        dup = self._row("x2")
        self.assertEqual(dup["duplicate_of"], old["id"])

    # ---------- 同周同类型天气不再每天重复提醒 ----------
    def test_same_weather_topic_once_per_week(self):
        mon = TODAY - timedelta(days=TODAY.weekday())
        a = policy.rule_result({"id": "w1", "source": "nmc_weather", "title": "德清天气提醒：晴，-4~8℃",
                                "summary": "", "rule_level": 64, "url": "https://www.nmc.cn/x",
                                "payload": {"event_date": (mon + timedelta(days=7)).isoformat()}},
                               {"why": ""}, self.cfg, TODAY)
        b = policy.rule_result({"id": "w2", "source": "nmc_weather", "title": "德清天气提醒：晴，-5~7℃",
                                "summary": "", "rule_level": 64, "url": "https://www.nmc.cn/x",
                                "payload": {"event_date": (mon + timedelta(days=8)).isoformat()}},
                               {"why": ""}, self.cfg, TODAY)
        self.assertEqual(a["event_key"], b["event_key"])
        self.assertTrue(policy.duplicate_candidate(b, dict(a, extra={"event": a["event"]})))
        # 跨周是新事件
        c = policy.rule_result({"id": "w3", "source": "nmc_weather", "title": "德清天气提醒：晴，-4~8℃",
                                "summary": "", "rule_level": 64, "url": "https://www.nmc.cn/x",
                                "payload": {"event_date": (mon + timedelta(days=14)).isoformat()}},
                               {"why": ""}, self.cfg, TODAY)
        self.assertNotEqual(a["event_key"], c["event_key"])
        # 更冷的升级（severity 变化）仍是新提醒
        d = policy.rule_result({"id": "w4", "source": "nmc_weather", "title": "德清天气提醒：晴，-7~2℃",
                                "summary": "", "rule_level": 80, "url": "https://www.nmc.cn/x",
                                "payload": {"event_date": (mon + timedelta(days=8)).isoformat()}},
                               {"why": ""}, self.cfg, TODAY)
        self.assertEqual(a["event_key"], d["event_key"])
        self.assertFalse(policy.duplicate_candidate(d, dict(a, extra={"event": a["event"]})))

    # ---------- 早安简报：没有新增就不推；已发过的不重复推 ----------
    def test_brief_not_sent_when_no_new_items(self):
        self.s.check_daily_brief(self.cfg)
        self.notify.dispatch.assert_not_called()
        self.assertEqual([a for a in self.db.list_alerts(limit=10) if a.get("source") == "daily_brief"], [])

    def test_brief_only_new_unemailed_items_and_no_repeat(self):
        id_sent = self.db.save_alert({"item_id": "p1", "source": "dqnews", "decision": "ALERT", "level": 88,
                                      "title": "已紧急邮件发过的提醒", "deadline": TODAY.isoformat()})
        self.db.mark_alerts_email_sent([id_sent])
        id_new = self.db.save_alert({"item_id": "p2", "source": "dqnews", "decision": "NOTICE", "level": 72,
                                     "title": "明天截止的亲子试乘预约", "deadline": (TODAY + timedelta(days=1)).isoformat()})
        self.db.save_alert({"item_id": "p3", "source": "dqnews", "decision": "NOTICE", "level": 70,
                            "title": "同事件重复条目", "duplicate_of": id_new})
        self.db.save_alert({"item_id": "p4", "source": "dqnews", "decision": "DIGEST", "level": 45,
                            "title": "精选类不进简报", "event_key": "k"})
        self.s.check_daily_brief(self.cfg)
        self.assertEqual(self.notify.dispatch.call_count, 1)
        title, body = self.notify.dispatch.call_args.args[:2]
        self.assertIn("明天截止的亲子试乘预约", body)
        self.assertNotIn("已紧急邮件发过的提醒", body)
        self.assertNotIn("同事件重复条目", body)
        self.assertNotIn("精选类不进简报", body)
        self.assertEqual(self.db.get_alert(id_new)["email_sent"], 1)
        self.assertEqual(self.db.get_alert(id_new)["notified"], 1)
        # 第二天没有新增 → 不推
        self.db.set_kv("daily_brief_date", "2000-01-01")
        self.s.check_daily_brief(self.cfg)
        self.assertEqual(self.notify.dispatch.call_count, 1)

    # ---------- 汇总模式不再每 4 小时发普通条目；只即时发紧急的 ----------
    def test_digest_mode_only_priority_email_then_brief(self):
        id_alert = self.db.save_alert({"item_id": "u1", "source": "dqnews", "decision": "ALERT",
                                       "level": 90, "title": "高风险预警", "deadline": (TODAY + timedelta(days=5)).isoformat()})
        id_notice = self.db.save_alert({"item_id": "n1", "source": "dqnews", "decision": "NOTICE",
                                        "level": 72, "title": "下周才截止的机会",
                                        "deadline": (TODAY + timedelta(days=5)).isoformat()})
        self.s.check_email_digest(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count, 1)
        args = self.notify.send_email_digest.call_args.args[0]
        self.assertEqual([a["item_id"] for a in args], ["u1"])
        self.assertEqual(self.db.get_alert(id_alert)["email_sent"], 1)
        self.assertEqual(self.db.get_alert(id_notice)["email_sent"], 0)
        # 普通提醒留到早安简报；期间反复调用汇总不会再发邮件
        self.s.check_email_digest(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count, 1)
        self.s.check_daily_brief(self.cfg)
        self.assertEqual(self.notify.dispatch.call_count, 1)
        self.assertIn("下周才截止的机会", self.notify.dispatch.call_args.args[1])

    # ---------- 提示词带上近 30 天代表清单，要求 dup_of ----------
    def test_v2_prompt_has_recent_ref_ids_and_dup_of(self):
        items = [{"id": "a", "title": "T", "summary": "S", "category": "综合"}]
        recent = [{"id": 77, "created_at": "2026-12-20 10:00:00", "category": "安全反诈",
                   "title": "退税补贴类诈骗高发", "level": 45}]
        up = llm.build_user_prompt(self.cfg, items, recent)
        self.assertIn("ref_id=77", up)
        self.assertIn("dup_of", up)
        self.assertIn("退税补贴类诈骗高发", up)
        self.assertIn("dup_of", llm.build_system_prompt(self.cfg))

    # ---------- 安全/反诈打分与告警显著高于泛资讯 ----------
    def test_digest_score_prefers_security_and_hot(self):
        scam = {"title": "岁末年初退税补贴类诈骗高发 警方紧急提醒", "why": "冒充税务", "category": "安全反诈",
                "level": 45, "extra": {}}
        vuln_hot = {"title": "手机系统安全更新修复高危漏洞", "why": "影响安卓", "category": "科技与认知",
                    "level": 45, "extra": {"hot_topic": "某手机品牌紧急更新", "raw_level": 60}}
        noise = {"title": "阿加莎作品进入公版领域", "why": "", "category": "综合", "level": 45, "extra": {}}
        self.assertGreaterEqual(policy.digest_score(scam), policy.DIGEST_MIN_SCORE)
        self.assertGreaterEqual(policy.digest_score(vuln_hot), policy.DIGEST_MIN_SCORE)
        self.assertLess(policy.digest_score(noise), policy.DIGEST_MIN_SCORE)
        self.assertGreater(policy.digest_score(vuln_hot), policy.digest_score(noise))


class _FakeCfg:
    def __init__(self, cfg):
        self._cfg = cfg

    def plain(self):
        return copy.deepcopy(self._cfg)

    def get(self):
        return copy.deepcopy(self._cfg)


class HourlyPacingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = {"api_key": "k", "thresholds": {"notify": 60}, "sources": {},
                    "llm": {"enabled": True, "max_per_loop": 50, "batch_size": 5,
                            "max_tokens": 2600, "prescreen_min_level": 50, "daily_budget": 320}}
        self.s = scheduler.Scheduler(_FakeCfg(self.cfg), self.db, object())

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_hourly_cap_keeps_candidates_pending(self):
        for i in range(30):
            self.db.add_item({"id": "h%02d" % i, "source": "huzhou_gov", "category": "本地民生",
                              "title": "标题 %d" % i, "summary": "摘要", "rule_level": 70,
                              "rule_reason": "", "payload": {}})
        calls = []

        def fake(cfg, items, fallbacks, recent=None):
            calls.append([it["id"] for it in items])
            out = []
            for it, fb in zip(items, fallbacks):
                r = dict(fb)
                r["analyzed_by"] = "llm"
                r["why"] = "模型分析"
                out.append(r)
            return out, ""

        with mock.patch.object(scheduler.llm, "analyze_batch", side_effect=fake):
            self.s.process_pending()
        sent = [i for b in calls for i in b]
        self.assertEqual(len(sent), 20)               # daily 320 → 每小时上限 20
        self.assertEqual(self.db.pending_count(), 10)  # 其余保留待下一小时/下一次
        self.assertEqual(self.db.get_kv("llm_hour_used"), "20")


if __name__ == "__main__":
    unittest.main()
