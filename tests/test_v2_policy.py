# -*- coding: utf-8 -*-
"""Offline V2 integration tests; no outbound services or model are called."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock
from app import article, llm, policy, scheduler, sources, rules
from app.db import DB
from app.config import DEFAULT_CONFIG

TODAY=date.today()
BEGIN=(TODAY+timedelta(days=1)).isoformat()
END=(TODAY+timedelta(days=2)).isoformat()
CFG={"policy":{"enabled":True},"api_key":"test","profile":{"location":"浙江省湖州市德清县"},
     "sources":{},"llm":{"enabled":True},"thresholds":{"notify":60,"silent_start":"00:00","silent_end":"00:00"},
     "schedule":{}}
BODY=f"德清杭德市域铁路将开展亲子试乘活动，{BEGIN}开始预约，{END}截止。名额有限，请通过官方预约入口报名。"
def item(i="rail1", **kw):
    d={"id":i,"source":"dqnews","title":"杭德市域铁路亲子试乘预约","summary":"活动标题",
       "article_text":BODY,"url":"https://www.dqnews.com.cn/dqnews/system/2026/12/28/123.shtml",
       "published":TODAY.isoformat(),"category":"本地民生","rule_level":40,"payload":{}}
    d.update(kw);return d
def raw(i="rail1",**kw):
    d={"id":i,"decision":"NOTICE","relevant":True,"valid":True,"category":"本地民生",
       "title":"杭德市域铁路亲子试乘","why":"适合德清家庭亲子体验",
       "actions":["通过官方预约入口报名"],"evidence":"德清杭德市域铁路将开展亲子试乘活动",
       "action_evidence":"名额有限，请通过官方预约入口报名",
       "event":{"kind":"家庭体验","subject":"杭德市域铁路","region":"德清","period":BEGIN,
                "phase":"预约","start":BEGIN,"deadline":END}}
    d.update(kw);return d
def analyze(it,r=None):
    b=rules.rule_analyze(it)
    return policy.model_result(it,r or raw(it["id"]),b,CFG,TODAY)

class Config:
    def plain(self): return CFG

class PolicyTests(unittest.TestCase):
    def test_prompt_contains_opportunities_and_no_forced_actions(self):
        p=llm.build_system_prompt(CFG)
        self.assertIn("试乘抢票",p);self.assertIn("NOTICE",p);self.assertNotIn("至少给 60",p)
    def test_realistic_optional_rail_ticket_notice(self):
        a=analyze(item());self.assertEqual(a["decision"],"NOTICE");self.assertTrue(a["event_key"]);self.assertTrue(a["evidence"])
    def test_unverified_hot_topic(self):
        self.assertEqual(analyze(item(source="hot_boards"))["decision"],"VERIFY")
    def test_no_original_body(self):
        self.assertEqual(analyze(item(article_text=""))["decision"],"VERIFY")
    def test_invented_quote(self):
        self.assertEqual(analyze(item(),raw(evidence="每人免费两张高铁车票"))["decision"],"VERIFY")
    def test_invented_action_quote(self):
        self.assertEqual(analyze(item(),raw(action_evidence="在不存在的入口买票"))["decision"],"VERIFY")
    def test_generalized_identity_not_rejected(self):
        body="2026年12月30日，杭德市域铁路正式开通运营，从德清到杭州黄龙体育中心全程10元，不用换乘。"
        it=item("metro",title="杭州的地铁，开到了湖州德清",article_text=body,
                url="https://www.dqnews.com.cn/dqnews/system/2026/12/28/035362999.shtml")
        r=policy.model_result(it, raw("metro", title="杭德市域铁路12月30日开通", why="地铁通到杭州",
            actions=["12月30日起可乘坐"], evidence="2026年12月30日，杭德市域铁路正式开通运营",
            action_evidence="从德清到杭州黄龙体育中心全程10元",
            event={"kind":"公共设施开通","subject":"杭德市域铁路（贯通杭州地铁10号线）","region":"德清—杭州",
                   "period":"2026-12-30","phase":"开始","start":"2026-12-30","deadline":""}),
            rules.rule_analyze(dict(it)), CFG, TODAY)
        self.assertEqual(r["decision"], "NOTICE")

    def test_loose_identity_matching(self):
        self.assertTrue(policy._loose_contains("杭德市域铁路开通及票根文旅优惠", "杭德市域铁路开通已经进入倒计时"))
        self.assertTrue(policy._loose_contains("德清县武康街道", "武康街道百乐街热闹起来"))
        self.assertFalse(policy._loose_contains("上海虹桥火车站", "德清县武康街道"))
        self.assertFalse(policy._loose_contains("德清", "上海虹桥火车站"))

    def test_quote_supported_tolerates_rephrasing(self):
        art="凭杭德市域铁路试乘体验券票根，德清多个景点推出专项优惠，下渚湖景区首道大门票免费。"
        self.assertTrue(policy._quote_supported("凭杭德市域铁路试乘票根，德清多个景点推出专项优惠", art))
        self.assertFalse(policy._quote_supported("每人免费领取两张高铁票", art))

    def test_region_hierarchy_and_suffixes(self):
        self.assertTrue(policy._region_ok("浙江省湖州市德清县", "德清多个景点推出优惠"))
        self.assertTrue(policy._region_ok("德清县武康街道", "武康街道百乐街热闹起来"))
        self.assertFalse(policy._region_ok("上海市浦东新区", "德清多个景点推出优惠"))

    def test_outside_area(self):
        self.assertEqual(analyze(item(),raw(relevant=False))["decision"],"IGNORE")
    def test_model_missing_decision(self):
        self.assertEqual(analyze(item(),{"level":99})["decision"],"VERIFY")
    def test_expired_deadline(self):
        past=(TODAY-timedelta(days=1)).isoformat()
        it=item(article_text=BODY+"旧窗口"+past)
        self.assertEqual(analyze(it,raw(event=dict(raw()["event"],deadline=past)))["decision"],"IGNORE")
    def test_date_not_in_original(self):
        self.assertEqual(analyze(item(),raw(event=dict(raw()["event"],deadline="2099-01-01")))["decision"],"VERIFY")
    def test_ordinary_activity_digest(self):
        self.assertEqual(analyze(item(),raw(decision="DIGEST",actions=[]))["decision"],"DIGEST")
    def test_verified_distinct_rounds(self):
        self.assertNotEqual(analyze(item())["event_key"],analyze(item(),raw(event=dict(raw()["event"],period="第二场")))["event_key"])
    def test_trust_rejects_fake_domains(self):
        for url in ("http://deqing.gov.cn.evil.invalid/x","http://127.0.0.1/a","http://www.deqing.gov.cn@evil.invalid/a","file:///etc/passwd"):
            self.assertFalse(policy.trust_url(url))
    def test_article_extractor_ignores_navigation(self):
        h="<html><nav>导航栏请抢票99次</nav><article><p>"+BODY+"</p><footer>广告</footer></article></html>"
        x=article.extract_body(h);self.assertIn("名额有限",x);self.assertNotIn("导航栏",x);self.assertNotIn("广告",x)
    def test_no_whole_page_fallback(self):
        self.assertEqual(article.extract_body("<html><nav>"+BODY+"</nav><div>普通列表</div></html>"),"")
    def test_family_query_source_filter(self):
        self.assertTrue(sources._bing_keep("德清杭德市域铁路试乘抢票","限量预约"))
        self.assertGreaterEqual(rules.keyword_score("德清市域铁路试乘预约")[0],26)
    def test_config_defaults_for_existing_config_merge(self):
        self.assertTrue(DEFAULT_CONFIG["policy"]["enabled"])
        self.assertTrue(any("试乘" in q for q in DEFAULT_CONFIG["policy"]["family_opportunity_queries"]))
    def test_official_warning_works_without_model(self):
        it=item(source="nmc_alarm",title="浙江省湖州市德清县气象台发布低温橙色预警信号",
                payload={"alertid":"test","issuetime":TODAY.isoformat()},article_text="")
        self.assertEqual(policy.rule_result(it,rules.rule_analyze(it),CFG,TODAY)["decision"],"ALERT")
    def test_neighbor_warning_not_local(self):
        it=item(source="nmc_alarm",title="浙江省湖州市安吉县气象台发布低温橙色预警信号",
                payload={"alertid":"test","issuetime":TODAY.isoformat()})
        self.assertEqual(policy.rule_result(it,rules.rule_analyze(it),CFG,TODAY)["decision"],"IGNORE")
    def test_old_signup_window(self):
        it=item(source="ruankao_signup",payload={"windows":[["2020-01-01 10:00","2020-01-07 17:00"]]})
        self.assertEqual(policy.rule_result(it,rules.rule_analyze(it),CFG,TODAY)["decision"],"IGNORE")
    def test_end_to_end_llm_batch(self):
        it=item();fb=rules.rule_analyze(it)
        with mock.patch.object(llm,"chat",return_value=(True,json.dumps({"items":[raw()]},ensure_ascii=False),{})):
            out,err=llm.analyze_batch(CFG,[it],[fb])
        self.assertFalse(err);self.assertEqual(out[0]["decision"],"NOTICE")

class PersistTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=os.path.join(self.temp.name,"alerts.db")
        self.db=DB(self.path);self.notifier=mock.Mock()
        self.notifier.send_alert.return_value={"desktop":{"ok":True}}
        self.s=scheduler.Scheduler(Config(),self.db,self.notifier)
    def tearDown(self):
        self.db.close();self.temp.cleanup()
    def store(self,it,r=None):
        self.db.add_item(it); self.s._save_results([it],[analyze(it,r)],CFG)
        return next(a for a in self.db.list_alerts() if a["item_id"]==it["id"])
    def test_dedup_persistent_across_restart(self):
        a=self.store(item()); self.db.close(); self.db=DB(self.path);self.s.db=self.db
        b=self.store(item("rail2",url="https://www.deqing.gov.cn/art/abc"),raw("rail2"))
        self.assertEqual(b["duplicate_of"],a["id"])
        self.assertEqual(len(self.db.alerts_to_notify(60,v2=True)),1)
    def test_distinct_round_not_suppressed(self):
        a=self.store(item())
        b=self.store(item("rail2"),raw("rail2",event=dict(raw()["event"],period="第二场")))
        self.assertEqual(b["duplicate_of"],0);self.assertNotEqual(a["event_key"],b["event_key"])
    def test_repeat_reanalysis_preserves_delivery(self):
        a=self.store(item()); self.db.mark_alert_notified(a["id"])
        self.s._save_results([item()],[analyze(item())],CFG)
        self.assertEqual(self.db.get_alert(a["id"])["notified"],1)
    def test_no_false_high_rule_fallback(self):
        it=item("noise",source="hot_boards",rule_level=98)
        self.db.add_item(it); self.s._save_results([it],[rules.rule_analyze(it)],CFG)
        self.assertFalse(self.db.alerts_to_notify(0,v2=True))
    def test_old_legacy_rows_not_sent_after_upgrade(self):
        self.db.save_alert({"item_id":"old","level":99,"title":"legacy"})
        self.assertFalse(self.db.alerts_to_notify(0,v2=True))
        self.assertEqual(len(self.db.alerts_to_notify(0)),1)
    def test_brief_recap_includes_already_notified_notice(self):
        a=self.store(item()); self.db.mark_alert_notified(a["id"])
        self.db.save_alert({"item_id":"wx1","source":"nmc_weather","category":"天气预报",
                            "title":"德清天气提醒 01-01：晴，-4~8℃","level":72,"decision":"NOTICE","event_key":"k1"})
        since=(datetime.now()-timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        rows=self.db.v2_brief_items(since=since)
        self.assertEqual(rows[0]["id"],a["id"]); self.assertEqual(rows[0]["decision"],"NOTICE")
        self.assertTrue(any(r["source"]=="nmc_weather" for r in rows))
    def test_digest_not_pushed(self):
        a=self.store(item(),raw(decision="DIGEST",actions=[]))
        self.assertFalse(self.db.alerts_to_notify(0,v2=True))
        self.assertEqual(self.db.v2_brief_items()[0]["id"],a["id"])
    def test_scheduler_real_source_enrichment_and_normalization(self):
        it=item();it.pop("article_text");self.db.add_item(it)
        with mock.patch.object(article,"fetch_detail",return_value=BODY),mock.patch.object(llm,"chat",return_value=(True,json.dumps({"items":[raw()]},ensure_ascii=False),{})):
            self.s.process_pending(CFG)
        a=self.db.alerts_to_notify(60,v2=True)[0]
        self.assertEqual(a["decision"],"NOTICE")
    def test_structured_alert_not_waiting_for_model(self):
        it=item("warn",source="nmc_alarm",title="德清县气象台发布低温橙色预警信号",
                payload={"alertid":"test","issuetime":TODAY.isoformat()})
        self.db.add_item(it)
        with mock.patch.object(self.s,"_analyze_paused",return_value=True),mock.patch.object(llm,"analyze_batch",side_effect=AssertionError("model not called")):
            self.s.process_pending(CFG)
        self.assertEqual(self.db.alerts_to_notify(60,v2=True)[0]["decision"],"ALERT")
    def test_independent_event_not_category_cooled_down(self):
        self.store(item());self.store(item("rail2"),raw("rail2",event=dict(raw()["event"],period="第二场")))
        with mock.patch.object(scheduler,"is_silent",return_value=False):
            self.s.notify_new_alerts(CFG)
        self.assertEqual(self.notifier.send_alert.call_count,2)
    def test_failed_delivery_not_marked_success(self):
        a=self.store(item());self.notifier.send_alert.return_value={"desktop":{"ok":False}}
        with mock.patch.object(scheduler,"is_silent",return_value=False):
            self.s.notify_new_alerts(CFG)
        self.assertEqual(self.db.get_alert(a["id"])["notified"],0)
    def test_signup_and_insurance_never_share_key(self):
        a=self.store(item())
        b=self.store(item("rail2",article_text=BODY+"德清医保申领"),raw("rail2",event=dict(raw()["event"],kind="医保",subject="医保")))
        self.assertNotEqual(a["event_key"],b["event_key"]);self.assertEqual(b["duplicate_of"],0)

if __name__=="__main__": unittest.main()

class WeatherRuleTests(unittest.TestCase):
    """达到提醒阈值的天气预报应进入提醒，而不是只留在看板。"""

    def _wx(self, level):
        return {"id": "w1", "source": "nmc_weather", "title": "德清天气提醒 01-01：晴，-4~8℃",
                "summary": "", "rule_level": level, "url": "https://www.nmc.cn/x",
                "payload": {"event_date": (TODAY + timedelta(days=2)).isoformat()}}

    def test_threshold_weather_becomes_notice(self):
        r = policy.rule_result(self._wx(64), {"why": ""}, CFG, TODAY)
        self.assertEqual(r["decision"], "NOTICE")
        self.assertEqual(r["urgency"], "天气提醒")
        self.assertTrue(r["event_key"])

    def test_mild_weather_stays_digest(self):
        r = policy.rule_result(self._wx(48), {"why": ""}, CFG, TODAY)
        self.assertEqual(r["decision"], "DIGEST")
        self.assertEqual(r["event_key"], "")

    def test_colder_update_is_a_new_alert(self):
        a = policy.rule_result(self._wx(64), {"why": ""}, CFG, TODAY)
        b = policy.rule_result(self._wx(80), {"why": ""}, CFG, TODAY)
        self.assertEqual(a["event_key"], b["event_key"])
        self.assertNotEqual(a["event_revision"], b["event_revision"])
        prev = dict(a, extra={"event": a["event"]})
        self.assertFalse(policy.duplicate_candidate(b, prev))

    def test_same_forecast_is_deduplicated(self):
        a = policy.rule_result(self._wx(64), {"why": ""}, CFG, TODAY)
        b = policy.rule_result(self._wx(64), {"why": ""}, CFG, TODAY)
        prev = dict(a, extra={"event": a["event"]})
        self.assertTrue(policy.duplicate_candidate(b, prev))
