# -*- coding: utf-8 -*-
"""邮件回复评价闭环与“只推需要行动/非常重要”合并推送测试。"""
import copy
import os
import tempfile
import unittest
from datetime import date
from email.mime.text import MIMEText
from email.header import Header
from unittest import mock

from app import feedback, llm, notify, policy, scheduler
from app.config import DEFAULT_CONFIG
from app.db import DB


def _cfg():
    c = copy.deepcopy(DEFAULT_CONFIG)
    c["api_key"] = "test"
    c["profile"]["location"] = "浙江省湖州市德清县"
    c["schedule"]["pause_analyze_start"] = ""
    c["schedule"]["pause_analyze_end"] = ""
    c["thresholds"]["silent_start"] = "00:00"
    c["thresholds"]["silent_end"] = "00:00"
    c["thresholds"]["daily_brief"] = "00:00"
    c["notify"]["email"].update(enabled=True, smtp_host="smtp.qq.com", password="fake",
                                username="1666013677@qq.com", to="1666013677@qq.com",
                                knowledge_time="00:00", knowledge_limit=3, digest_mode=True)
    return c


class _Cfg:
    def __init__(self, data):
        self.data = data

    def plain(self):
        return self.data


class ReplyParseTests(unittest.TestCase):
    def test_parse_numbered_votes(self):
        votes = dict((i, (v, l)) for i, v, l in feedback.parse_reply("1 有用\n2 没用\n3 重复"))
        self.assertEqual(votes[1], (1, "有用"))
        self.assertEqual(votes[2], (-1, "没用"))
        self.assertEqual(votes[3], (-1, "重复"))

    def test_parse_inline_and_quoted_tail_ignored(self):
        body = ("1：有用 2👍 3 太泛\n"
                "-----原始邮件-----\n"
                "1. [需要行动·本地民生] 德清停水通知\n"
                "2. [需要行动·软考] 报名开始\n"
                "3 有用")
        votes = dict((i, (v, l)) for i, v, l in feedback.parse_reply(body))
        self.assertEqual(votes[1][0], 1)
        self.assertEqual(votes[2][0], 1)
        self.assertEqual(votes[3][0], -1)
        self.assertEqual(len(votes), 3)

    def test_parse_quote_prefix_skipped(self):
        body = "> 1. 旧内容\n2 重复\n"
        votes = feedback.parse_reply(body)
        self.assertEqual(votes, [(2, -1, "重复")])

    def test_parse_all_and_single(self):
        votes = feedback.parse_reply("全部有用", total=3)
        self.assertEqual([v[0] for v in votes], [1, 2, 3])
        self.assertTrue(all(v[1] == 1 for v in votes))
        single = feedback.parse_reply("这条没用", total=1)
        self.assertEqual(single, [(1, -1, "没用")])


class FeedbackDBTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_email_map_exact_and_subject_fallback(self):
        aid = self.db.save_alert({"item_id": "i1", "source": "s", "category": "综合",
                                  "title": "德清停水通知", "level": 70, "decision": "NOTICE"})
        mid = "<abc.123@personal-alert.local>"
        self.db.add_email_map(mid, [{"id": aid, "title": "德清停水通知"}],
                              kind="brief", subject="早安简报 2027-01-03：1 条重要提醒")
        m = self.db.email_map_for_reply([mid], subject="Re: 早安简报")
        self.assertEqual(m["alert_ids"], [aid])
        m2 = self.db.email_map_for_reply([], subject="回复：早安简报 2027-01-03：1 条重要提醒")
        self.assertEqual(m2["alert_ids"], [aid])
        # 无主题且无引用时不瞎猜
        self.assertIsNone(self.db.email_map_for_reply([], subject="完全不相关的邮件"))

    def test_feedback_counts_and_prompt(self):
        aid = self.db.save_alert({"item_id": "i1", "source": "s", "category": "安全反诈",
                                  "title": "岁末退税补贴诈骗高发", "level": 60, "decision": "DIGEST"})
        self.db.add_feedback(aid, "i1", "岁末退税补贴诈骗高发", 1, "有用")
        self.db.add_feedback(0, "", "某款新手机发布", -1, "没用")
        self.db.add_feedback(0, "", "某政策再次解读", -1, "重复")
        self.assertEqual(self.db.feedback_counts(), {"positive": 1, "negative": 2})
        txt = feedback.prompt_text(self.db)
        self.assertIn("岁末退税补贴诈骗高发", txt)
        self.assertIn("某款新手机发布", txt)
        self.assertIn("某政策再次解读", txt)
        self.assertIn("只关心“需要行动的事项”和“非常重要的事项”", txt)


class _FakeIMAP:
    instances = []

    def __init__(self, raw, expected_from="1666013677@qq.com"):
        self.raw = raw
        self.seen_calls = []
        _FakeIMAP.instances.append(self)

    def login(self, user, pwd):
        return "OK", [b""]

    def select(self, mailbox, readonly=False):
        return "OK", [b"1"]

    def search(self, *args):
        return "OK", [b"1"]

    def fetch(self, num, spec):
        return "OK", [(b"1 (BODY[])", self.raw)]

    def store(self, num, op, flag):
        self.seen_calls.append((num, op, flag))
        return "OK", [b""]

    def logout(self):
        return "BYE", [b""]


class IMAPFeedbackTests(unittest.TestCase):
    def setUp(self):
        _FakeIMAP.instances.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = _cfg()
        self.aid = self.db.save_alert({"item_id": "i1", "source": "s", "category": "本地民生",
                                       "title": "德清停水通知", "level": 70, "decision": "NOTICE"})
        self.bid = self.db.save_alert({"item_id": "i2", "source": "s", "category": "安全反诈",
                                       "title": "退税补贴诈骗高发", "level": 60, "decision": "DIGEST"})
        self.orig_mid = "<brief-1@personal-alert.local>"
        self.db.add_email_map(self.orig_mid, [
            {"id": self.aid, "title": "德清停水通知"},
            {"id": self.bid, "title": "退税补贴诈骗高发"},
        ], kind="brief", subject="早安简报 2027-01-03")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _raw(self, sender, body, in_reply_to=None, subject="Re: 早安简报 2027-01-03", msgid="<r1@qq.com>"):
        msg = MIMEText(body, "plain", "utf-8")
        msg["From"] = sender
        msg["To"] = "1666013677@qq.com"
        msg["Subject"] = Header(subject, "utf-8")
        msg["Message-ID"] = msgid
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        return msg.as_bytes()

    def test_check_replies_stores_feedback_and_marks_seen(self):
        raw = self._raw("1666013677@qq.com", "1 有用\n2 重复", in_reply_to=self.orig_mid)
        fake = mock.patch("app.feedback.imaplib.IMAP4_SSL", side_effect=lambda *a, **k: _FakeIMAP(raw))
        with fake:
            n = feedback.check_replies(self.cfg, self.db)
            self.assertEqual(n, 2)
            conn = _FakeIMAP.instances[-1]
        rows = self.db.list_feedback()
        self.assertEqual(len(rows), 2)
        by_id = {r["alert_id"]: r for r in rows}
        self.assertEqual(by_id[self.aid]["verdict"], 1)
        self.assertEqual(by_id[self.aid]["label"], "有用")
        self.assertEqual(by_id[self.bid]["label"], "重复")
        self.assertTrue(any(c[2] == "\\Seen" for c in conn.seen_calls))
        # 同一封回复第二次轮询不会重复记
        with mock.patch("app.feedback.imaplib.IMAP4_SSL", side_effect=lambda *a, **k: _FakeIMAP(raw)):
            n2 = feedback.check_replies(self.cfg, self.db)
        self.assertEqual(n2, 0)
        self.assertEqual(len(self.db.list_feedback()), 2)

    def test_unknown_sender_ignored_without_touching_read_flag(self):
        raw = self._raw("stranger@example.com", "1 有用 2 有用", in_reply_to=self.orig_mid, msgid="<r2@x>")
        with mock.patch("app.feedback.imaplib.IMAP4_SSL", side_effect=lambda *a, **k: _FakeIMAP(raw)):
            n = feedback.check_replies(self.cfg, self.db)
        self.assertEqual(n, 0)
        self.assertEqual(len(self.db.list_feedback()), 0)
        self.assertEqual(_FakeIMAP.instances[-1].seen_calls, [])

    def test_own_outgoing_alert_mail_is_not_parsed_as_reply(self):
        # 系统发出的原始提醒邮件也会出现在自己邮箱的收件箱里，不能被当成“回复评价”
        msg = MIMEText("1. [需要行动·本地民生] 德清停水通知\n【回复本邮件即可评价】\n1 有用 2 没用 3 重复", "plain", "utf-8")
        msg["From"] = "1666013677@qq.com"
        msg["To"] = "1666013677@qq.com"
        msg["Subject"] = Header("早安简报 2027-01-03", "utf-8")
        msg["Message-ID"] = self.orig_mid
        msg["X-Personal-Alert"] = "1"
        raw = msg.as_bytes()
        with mock.patch("app.feedback.imaplib.IMAP4_SSL", side_effect=lambda *a, **k: _FakeIMAP(raw)):
            n = feedback.check_replies(self.cfg, self.db)
        self.assertEqual(n, 0)
        self.assertEqual(len(self.db.list_feedback()), 0)
        self.assertEqual(_FakeIMAP.instances[-1].seen_calls, [])

    def test_subject_fallback_without_in_reply_to(self):
        raw = self._raw("1666013677@qq.com", "1没用 2有用", in_reply_to=None, msgid="<r3@qq.com>")
        with mock.patch("app.feedback.imaplib.IMAP4_SSL", side_effect=lambda *a, **k: _FakeIMAP(raw)):
            n = feedback.check_replies(self.cfg, self.db)
        self.assertEqual(n, 2)
        rows = self.db.list_feedback()
        self.assertEqual(len(rows), 2)


class MailFormattingTests(unittest.TestCase):
    def test_footer_contains_reply_instructions(self):
        alerts = [{"decision": "NOTICE", "category": "本地民生", "title": "德清停水通知",
                   "level": 70, "why": "影响家里用水", "actions": ["提前储水"], "source": "deqing_gov"}]
        title, body = notify.format_email_digest(alerts, _cfg())
        self.assertIn("回复本邮件即可评价", body)
        self.assertIn("1 有用", body)
        self.assertIn("需要行动", body)

    def test_send_email_digest_records_message_map(self):
        tmp = tempfile.TemporaryDirectory()
        db = DB(os.path.join(tmp.name, "t.db"))
        try:
            aid = db.save_alert({"item_id": "i1", "source": "s", "category": "综合",
                                 "title": "德清停水通知", "level": 70, "decision": "NOTICE"})
            cfg = _cfg()
            n = notify.Notifier(lambda: cfg, db)
            captured = {}

            def fake_email(em, title, body, message_id=None):
                captured["message_id"] = message_id
                return True, ""

            n._email = fake_email
            ok, err, subject = n.send_email_digest([{"id": aid, "decision": "NOTICE",
                                                     "category": "综合", "title": "德清停水通知",
                                                     "level": 70}], cfg)
            self.assertTrue(ok)
            self.assertIn("@personal-alert.local", captured["message_id"])
            m = db.get_email_map(captured["message_id"])
            self.assertEqual(m["alert_ids"], [aid])
        finally:
            db.close()
            tmp.cleanup()

    def test_system_prompt_injects_feedback(self):
        cfg = _cfg()
        cfg["_feedback_text"] = "【用户邮件回复评价】测试反馈：不要再推新手机发布"
        prompt = llm.build_system_prompt(cfg)
        self.assertIn("不要再推新手机发布", prompt)
        self.assertIn("只推“需要行动的事项”和“非常重要的事项”", prompt)


class BriefMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.cfg = _cfg()
        self.cfg["notify"]["email"]["knowledge_enabled"] = False
        self.notify = mock.Mock()
        self.notify.dispatch.return_value = {"email": {"ok": True}}
        self.s = scheduler.Scheduler(_Cfg(self.cfg), self.db, self.notify)
        self.db.set_kv("email_digest_init", "1")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _alert(self, iid, title, decision, level=65, category="综合", **kw):
        return self.db.save_alert({
            "item_id": iid, "source": kw.pop("source", "deqing_gov"), "category": category,
            "title": title, "level": level, "decision": decision,
            "event_key": kw.pop("event_key", "k-" + iid), "event_revision": "r",
            "analyzed_by": "llm", "why": "和家人有关", "actions": ["尽快处理"], **kw,
        })

    def test_brief_merges_high_value_digest_and_skips_cognition_noise(self):
        self._alert("notice", "德清明天停水通知", "NOTICE", level=72, category="本地民生")
        self._alert("scam", "岁末年初退税补贴类诈骗高发 警方紧急提醒", "DIGEST",
                    level=55, category="安全反诈")
        self._alert("ai", "某开源大模型发布新版本 性能提升", "DIGEST", level=50,
                    category="科技与认知", source="news_rss")
        self.s.send_daily_brief("2027-01-03", __import__("datetime").datetime.now(), self.cfg)
        self.assertEqual(self.notify.dispatch.call_count, 1)
        body = self.notify.dispatch.call_args.kwargs.get("body") or self.notify.dispatch.call_args.args[1]
        self.assertIn("德清明天停水通知", body)
        self.assertIn("退税补贴类诈骗", body)
        self.assertNotIn("某开源大模型发布新版本", body)
        self.assertIn("回复本邮件即可评价", body)
        rows = self.db._q("SELECT item_id, email_sent FROM alerts ORDER BY id")
        sent = {r["item_id"]: r["email_sent"] for r in rows}
        self.assertEqual(sent["notice"], 1)
        self.assertEqual(sent["scam"], 1)
        # 认知类没有进简报，也保持未发邮件（后台观察/看板可见）
        self.assertEqual(sent["ai"], 0)

    def test_brief_without_anything_does_not_send(self):
        self._alert("ai", "某开源大模型发布新版本 性能提升", "DIGEST", level=50,
                    category="科技与认知", source="news_rss")
        self.s.send_daily_brief("2027-01-03", __import__("datetime").datetime.now(), self.cfg)
        self.assertEqual(self.notify.dispatch.call_count, 0)

    def test_dispatch_message_id_recorded_for_brief_replies(self):
        self._alert("notice", "德清明天停水通知", "NOTICE", level=72, category="本地民生")
        self.notify.dispatch.return_value = {"email": {"ok": True, "message_id": "<b1@personal-alert.local>"}}
        self.s.send_daily_brief("2027-01-03", __import__("datetime").datetime.now(), self.cfg)
        m = self.db.get_email_map("<b1@personal-alert.local>")
        self.assertIsNotNone(m)
        self.assertEqual(m["kind"], "brief")
        self.assertEqual(len(m["alert_ids"]), 1)


if __name__ == "__main__":
    unittest.main()
