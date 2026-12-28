# -*- coding: utf-8 -*-
"""Offline regression tests for the email-first hot-list radar."""
import copy
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from unittest import mock

from app import article, llm, policy, radar, scheduler, sources
from app.config import DEFAULT_CONFIG, _normalize
from app.db import DB
from app.notify import format_email_digest

TODAY=date.today()
NOW=datetime.now()
RAIL="德清市域铁路试乘抢票"
URL="https://www.deqing.gov.cn/art/rail2026.html"
BEGIN=TODAY.isoformat()
END=(TODAY+timedelta(days=1)).isoformat()
BODY=f"德清市域铁路开展试乘体验，{BEGIN}开始预约，{END}截止，名额有限，通过官方入口报名。"
TECH_TITLE="某厂商开源新一代模型"
TECH_URL="https://openai.com/index/test-release/"
TECH_BODY="某厂商开源新一代模型 Alpha 2，发布了该模型源代码及使用说明。"

def cfg():
    c=copy.deepcopy(DEFAULT_CONFIG)
    c["api_key"]="fake"
    c["profile"]["location"]="浙江省湖州市德清县"
    c["schedule"]["pause_analyze_start"]=""
    c["schedule"]["pause_analyze_end"]=""
    c["notify"]["email"].update(enabled=True,smtp_host="fake",password="fake",to="x@example.test",
                                 knowledge_time="00:00",knowledge_limit=2)
    return c

def rail_raw(i):
    return {"id":i,"decision":"NOTICE","topic_match":True,"relevant":True,"valid":True,
            "category":"家庭体验","title":"德清市域铁路试乘预约","why":"适合家庭出行体验",
            "evidence":"德清市域铁路开展试乘体验","actions":["通过官方入口报名"],
            "action_evidence":"名额有限，通过官方入口报名",
            "event":{"kind":"家庭体验","subject":"德清市域铁路","region":"德清","period":BEGIN,
                     "phase":"预约","start":BEGIN,"deadline":END}}

def tech_raw(i):
    return {"id":i,"decision":"DIGEST","topic_match":True,"relevant":True,"valid":True,
            "category":"科技与认知","title":TECH_TITLE,"why":"开发与本地模型评估有新的可选方案",
            "evidence":"发布了该模型源代码及使用说明","actions":[],
            "event":{"kind":"模型发布","subject":"Alpha 2","region":"不限地域","period":"Alpha 2","phase":"发布"}}

def rss(title=RAIL, url=URL,pub=None):
    return {"title":title,"link":url,"desc":title,"pub":pub or format_datetime(NOW)}

def hot_item(title,board="微博热搜",rank=1):
    return {"id":radar.topic_key(title+board),"title":title,"payload":{"board":board,"rank":rank}}

class Cfg:
    def __init__(self,data):
        self.data=data
    def plain(self):
        return self.data

class RadarTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=os.path.join(self.tmp.name,"t.db")
        self.db=DB(self.path)
        self.cfg=cfg()
        self.notify=mock.Mock()
        self.notify.send_email_digest.return_value=(True,"","title")
        self.s=scheduler.Scheduler(Cfg(self.cfg),self.db,self.notify)
        self.db.set_kv("email_digest_init","1")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def observe(self,title=RAIL,board="微博热搜",rank=1):
        return self.db.observe_hot(title,board,rank,NOW)

    def set_search(self,title=RAIL,kind="opportunity"):
        self.observe(title)
        self.db.hot_decision(radar.topic_key(title),{"decision":"SEARCH","kind":kind,"reason":"潜在价值"},NOW)

    def test_upgrade_v11_defaults_once(self):
        legacy={"policy":{"enabled":True},"sources":{"weibo_hot":{"enabled":False},"hot_boards":{"enabled":False}}}
        c=_normalize(legacy)
        self.assertTrue(c["sources"]["weibo_hot"]["enabled"])
        self.assertTrue(c["sources"]["hot_boards"]["enabled"])
        c["sources"]["weibo_hot"]["enabled"]=False
        self.assertFalse(_normalize(c)["sources"]["weibo_hot"]["enabled"])
        self.assertTrue(DEFAULT_CONFIG["sources"]["weibo_hot"]["enabled"])

    def test_no_keywords_blacklist_for_radar(self):
        x=sources._hot_item("weibo_hot","微博热搜",1,"美国某公司官宣开源新模型",1,"https://x.test",cfg=self.cfg)
        self.assertIsNotNone(x)
        self.assertIsNone(sources._hot_item("weibo_hot","微博热搜",100,RAIL,1,"https://x.test",cfg=self.cfg))

    def test_source_only_observes_not_pending_alerts(self):
        with mock.patch.dict(sources.SOURCE_FUNCS,{"weibo_hot":lambda c,d:[hot_item(RAIL),hot_item(TECH_TITLE)]}):
            self.assertEqual(self.s.run_source("weibo_hot",self.cfg),2)
        self.assertEqual(self.db.pending_count(),0)
        self.assertEqual(self.db.hot_stats(),{"new":2})
        self.assertFalse(self.db.list_alerts())

    def test_cross_board_aggregation_restart_and_rank(self):
        self.assertTrue(self.observe(RAIL))
        self.assertFalse(self.observe("最新消息："+RAIL,"抖音热榜",3))
        self.db.close()
        self.db=DB(self.path)
        self.assertFalse(self.observe(RAIL,"百度热搜",1))
        r=self.db.hot_candidates("new",NOW)[0]
        self.assertEqual(r["board_count"],3)
        self.assertEqual(r["best_rank"],1)
        self.assertFalse(self.db.list_alerts())

    def test_different_events_not_merged(self):
        for t in ("德清铁路试乘预约开始","德清铁路试乘预约取消","杭州铁路试乘预约开始","德清铁路试乘2027年预约开始"):
            self.assertTrue(self.observe(t))
        self.assertEqual(len(self.db.hot_candidates("new",NOW)),4)

    def test_exploration_reserve(self):
        rows=[{"id":str(i),"hint":2,"best_rank":i} for i in range(10)]
        rows+=[{"id":"explore","hint":0,"best_rank":1}]
        self.assertIn("explore",[r["id"] for r in radar.choose(rows,4)])

    def test_triage_rejects_unlisted_ids(self):
        self.observe()
        rows=self.db.hot_candidates("new",NOW)
        with mock.patch.object(llm,"chat",return_value=(True,json.dumps({"items":[{"id":"evil","decision":"SEARCH","kind":"risk"}]}),{})):
            self.assertIsNone(radar.triage(self.cfg,rows))

    def test_ignore_and_retry_persistence(self):
        self.observe()
        res={radar.topic_key(RAIL):{"decision":"IGNORE","kind":"opportunity","reason":"不相关"}}
        with mock.patch.object(radar,"triage",return_value=res),mock.patch.object(sources,"search_hot_topic") as se:
            radar.run(self.db,self.cfg,NOW)
            radar.run(self.db,self.cfg,NOW+timedelta(minutes=15))
        se.assert_not_called()
        self.assertEqual(self.db.hot_stats(),{"ignore":1})

    def test_triage_budget_and_failed_response_not_ignore(self):
        self.cfg["policy"]["hot_radar"]["triage_daily"]=1
        self.observe()
        self.observe(TECH_TITLE)
        with mock.patch.object(radar,"triage",return_value=None) as tri:
            radar.run(self.db,self.cfg,NOW)
            radar.run(self.db,self.cfg,NOW+timedelta(minutes=5))
        self.assertEqual(tri.call_count,1)
        self.assertEqual(self.db.hot_stats(),{"new":2})

    def test_search_filters_stale_unknown_domains_and_prefer_official(self):
        self.set_search()
        stale=format_datetime(NOW-timedelta(days=20))
        data=[rss(RAIL,"https://bad.example/true"),rss(RAIL,"https://news.cn/a",stale),
              rss(RAIL,"https://news.cn/news"),rss(RAIL,URL)]
        with mock.patch.object(sources,"_bing_rss",return_value=data) as search:
            items=sources.search_hot_topic(self.db.hot_candidates("search",NOW)[0],self.cfg,TODAY)
        self.assertEqual(items[0]["url"],URL)
        self.assertEqual(len(items),2)
        self.assertEqual(search.call_args.args[0],RAIL)
        self.assertNotIn(self.cfg["profile"]["location"],search.call_args.args[0])
        self.assertEqual(items[0]["source"],"hot_verify")

    def test_end_to_end_hot_topic_verified_once_and_priority_mail(self):
        self.set_search()
        with mock.patch.object(sources,"_bing_rss",return_value=[rss()]):
            self.assertEqual(radar.run(self.db,self.cfg,NOW),1)
        self.assertEqual(self.db.hot_stats(),{"waiting":1})
        self.assertFalse(self.db.list_alerts())
        i=self.db.pending_items()[0]["id"]
        with mock.patch.object(article,"fetch_detail",return_value=BODY),mock.patch.object(llm,"chat",return_value=(True,json.dumps({"items":[rail_raw(i)]},ensure_ascii=False),{})):
            self.s.process_pending(self.cfg)
        self.db.sync_hot_outcomes(NOW)
        self.assertEqual(self.db.hot_stats(),{"done":1})
        results=self.db.alerts_for_email(0,v2=True)
        self.assertEqual(len(results),1)
        self.assertEqual(results[0]["decision"],"NOTICE")
        # Even inside normal four-hour email interval, this confirmed window is urgent.
        self.db.set_kv("email_digest_last_ts",str(NOW.timestamp()))
        self.s.check_email_digest(self.cfg)
        self.s.check_email_digest(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count,1)
        self.assertFalse(self.db.alerts_for_email(0,v2=True))

    def test_missing_original_or_wrong_topic_never_push(self):
        a={"id":"hot1","source":"hot_verify","title":RAIL,"url":URL,"published":BEGIN,"article_text":BODY,
           "payload":{"hot_topic":RAIL},"rule_level":99}
        from app import rules
        raw=rail_raw("hot1")
        self.assertEqual(policy.model_result(a,dict(raw,topic_match=False),rules.rule_analyze(a),self.cfg)["decision"],"VERIFY")
        self.assertEqual(policy.model_result(dict(a,article_text=""),raw,rules.rule_analyze(a),self.cfg)["decision"],"VERIFY")
        self.assertEqual(policy.model_result(dict(a,url="https://news.cn/news/rail"),raw,rules.rule_analyze(a),self.cfg)["decision"],"VERIFY")

    def test_search_retry_bounded(self):
        self.set_search()
        with mock.patch.object(sources,"_bing_rss",return_value=[]):
            radar.run(self.db,self.cfg,NOW)
            radar.run(self.db,self.cfg,NOW+timedelta(minutes=20))
            radar.run(self.db,self.cfg,NOW+timedelta(hours=2))
        self.assertEqual(self.db.hot_stats(),{"unverified":1})

    def test_digest_requires_matching_and_current_source(self):
        from app import rules
        it={"id":"tech","source":"hot_verify","title":TECH_TITLE,"url":TECH_URL,"published":BEGIN,"article_text":TECH_BODY,
            "payload":{"hot_topic":TECH_TITLE},"rule_level":48}
        raw=tech_raw("tech")
        self.assertEqual(policy.model_result(it,raw,rules.rule_analyze(it),self.cfg)["decision"],"DIGEST")
        self.assertEqual(policy.model_result(dict(it,published="2020-01-01"),raw,rules.rule_analyze(it),self.cfg)["decision"],"VERIFY")

    def test_daily_knowledge_mail_only_verified_max_two_and_once(self):
        for i in range(3):
            self.db.save_alert({"item_id":"tech"+str(i),"title":"模型发布"+str(i),"url":TECH_URL,"source":"hot_verify",
                                "event_key":"e"+str(i),"event_revision":"rev","decision":"DIGEST","level":45,
                                "why":"开发价值","extra":{"evidence":"发布原文"}})
        self.db.save_alert({"item_id":"verify","decision":"VERIFY","source":"hot_verify","level":100,"event_key":"bad"})
        self.db.save_alert({"item_id":"dup","source":"hot_verify","decision":"DIGEST","level":45,"event_key":"e1","duplicate_of":1})
        self.s.check_email_digest(self.cfg)
        self.notify.send_email_digest.assert_not_called()
        self.s.check_knowledge_email(self.cfg)
        self.s.check_knowledge_email(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count,1)
        args=self.notify.send_email_digest.call_args.args[0]
        self.assertEqual(len(args),2)
        self.assertTrue(all(a["decision"]=="DIGEST" for a in args))
        title,body=format_email_digest(args,self.cfg)
        self.assertIn("个人情报精选",title)
        self.assertIn("原文依据",body)

    def test_failed_knowledge_mail_retries_without_marking_sent(self):
        self.db.save_alert({"item_id":"tech","source":"hot_verify","decision":"DIGEST","event_key":"e","level":45})
        self.notify.send_email_digest.return_value=(False,"fail","")
        self.s.check_knowledge_email(self.cfg)
        self.s.check_knowledge_email(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count,1)
        self.assertEqual(len(self.db.knowledge_for_email()),1)
        self.assertFalse(self.db.get_kv("knowledge_email_date"))
        self.db.set_kv("knowledge_email_retry","0")
        self.notify.send_email_digest.return_value=(True,"","")
        self.s.check_knowledge_email(self.cfg)
        self.assertFalse(self.db.knowledge_for_email())

    def test_no_action_from_redirect_to_knowledge_domain(self):
        import urllib.request
        h=article._TrustedRedirect(policy.trusted_action_url)
        req=urllib.request.Request(URL)
        self.assertIsNone(h.redirect_request(req,None,302,"",{},TECH_URL))
        self.assertTrue(policy.trust_url(TECH_URL))
        self.assertFalse(policy.trusted_action_url(TECH_URL))

    def test_immediate_email_failure_with_other_channel_success_recovers(self):
        self.cfg["notify"]["email"]["digest_mode"]=False
        aid=self.db.save_alert({"item_id":"mail-fail","decision":"NOTICE","level":72,"deadline":END})
        self.notify.send_alert.return_value={"email":{"ok":False},"desktop":{"ok":True}}
        with mock.patch.object(scheduler,"is_silent",return_value=False):
            self.s.notify_new_alerts(self.cfg)
            self.s.check_email_digest(self.cfg)
            self.s.check_email_digest(self.cfg)
        self.assertEqual(self.notify.send_email_digest.call_count,1)
        self.assertEqual(self.db.get_alert(aid)["email_sent"],1)

    def test_no_email_dup_in_immediate_mode(self):
        self.cfg["notify"]["email"]["digest_mode"]=False
        aid=self.db.save_alert({"item_id":"mail","decision":"NOTICE","level":72,"deadline":END})
        self.notify.send_alert.return_value={"email":{"ok":True}}
        with mock.patch.object(scheduler,"is_silent",return_value=False):
            self.s.notify_new_alerts(self.cfg)
        self.s.check_email_digest(self.cfg)
        self.assertEqual(self.db.get_alert(aid)["email_sent"],1)
        self.notify.send_email_digest.assert_not_called()

if __name__=="__main__":
    unittest.main()
