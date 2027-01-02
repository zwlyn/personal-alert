# -*- coding: utf-8 -*-
"""通知渠道：Windows 置顶弹窗+提示音、Server酱、通用 Webhook、邮件。"""
import logging
import os
import re
import smtplib
import subprocess
import sys
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
from urllib.parse import urlencode

from . import http_client as http
from .config import TMP_DIR

log = logging.getLogger("alert.notify")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
POPUP_SCRIPT = os.path.join(APP_DIR, "popup.py")


def _pythonw():
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def format_alert(alert):
    """把 alert 转成通知标题与正文。"""
    level = int(alert.get("level") or 0)
    label = {"ALERT":"重要提醒","NOTICE":"家庭/个人机会"}.get(alert.get("decision"))
    title = ("【%s】%s" % (label,(alert.get("title") or "").strip())) if label else "%s（%d分）" % ((alert.get("title") or "").strip(), level)
    parts = []
    if alert.get("why"):
        parts.append(str(alert["why"]))
    acts = alert.get("actions") or []
    if isinstance(acts, str):
        acts = [acts]
    if acts:
        parts.append("行动建议：\n" + "\n".join("%d. %s" % (i + 1, a) for i, a in enumerate(acts)))
    if alert.get("deadline"):
        parts.append("截止/日期：%s" % alert["deadline"])
    if alert.get("url"):
        parts.append("原文链接：%s" % alert["url"])
    parts.append("来源：%s · %s" % (alert.get("source", ""), alert.get("category", "")))
    return title, "\n".join(parts)


def format_email_digest(alerts, cfg, now=None):
    """把一批新重点提醒整理成一封汇总邮件（标题、正文）。"""
    n = (cfg or {}).get("notify") or {}
    em = n.get("email") or {}
    try:
        hours = int(em.get("digest_hours") or 4)
    except Exception:
        hours = 4
    now = now or time.localtime()
    now_s = time.strftime("%Y-%m-%d %H:%M", now)
    knowledge=bool(alerts) and all(a.get("decision")=="DIGEST" for a in alerts)
    v2=any(a.get("decision") for a in alerts)
    title = ("【个人情报精选】%s %d 条值得了解" if knowledge else
             "【家庭重要信息】%s 新增 %d 条重点提醒") % (time.strftime("%m-%d %H:%M", now), len(alerts))
    web = (cfg or {}).get("web") or {}
    port = web.get("port", 8765)
    host = str(web.get("host") or "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        board = "http://<服务器IP>:%s/（或 SSH 隧道访问 http://127.0.0.1:%s/）" % (port, port)
    else:
        board = "http://%s:%s/" % (host, port)
    lines = [
        "您好：",
        "",
        ("以下为已核实、有个人价值但无需立即行动的信息，共 %d 条：" if knowledge else
         "以下为最近新增的个人与家庭重要信息，共 %d 条：") % len(alerts),
        "",
    ]
    for i, a in enumerate(alerts, 1):
        label={"ALERT":"非常重要","NOTICE":"需要行动","DIGEST":"重要提醒"}.get(a.get("decision"))
        if label:
            lines.append("%d. [%s·%s] %s" % (i,label,a.get("category") or "综合",a.get("title") or ""))
        else:
            lines.append("%d. [%s分·%s] %s" % (i,int(a.get("level") or 0),a.get("category") or "综合",a.get("title") or ""))
        if a.get("urgency"):
            lines.append("   紧急度：" + str(a.get("urgency")))
        if a.get("why"):
            lines.append("   对你的意义：" + str(a.get("why")))
        evidence=(a.get("extra") or {}).get("evidence")
        if evidence:
            lines.append("   原文依据："+str(evidence)[:240])
        acts = a.get("actions") or []
        if acts:
            lines.append("   行动建议：")
            for j, act in enumerate(acts, 1):
                lines.append("     %d) %s" % (j, act))
        if a.get("deadline"):
            lines.append("   截止/日期：" + str(a.get("deadline")))
        if a.get("url"):
            lines.append("   原文链接：" + str(a.get("url")))
        meta = "   来源：%s" % (a.get("source") or "")
        by = a.get("analyzed_by") or ""
        if by:
            meta += " · 分析方式：%s" % ("AI 模型" if by == "llm" else by)
        lines.append(meta)
        lines.append("")
    lines.append("-" * 42)
    lines.append("【回复本邮件即可评价】直接回复，按编号写一行即可（可写多条），例如：")
    lines.append("  1 有用    2 没用    3 重复")
    lines.append("含义：有用=值得推；没用=不关心/无意义；重复=已经看过。评价会用于后续筛选，减少推送您不需要的内容。")
    if knowledge:
        lines.append("每天最多一封（默认 18:00），只推送与个人/家庭相关且近期未推过的重要新信息；没有新内容时不发送。")
    elif v2:
        lines.append("紧急/临近截止的事项会即时单独发送；其余需要行动和非常重要的事项每天早安简报合并一封，无新增则不发。")
    else:
        lines.append("本邮件由“家庭重要信息预警助手”自动发送：仅在有新的重点信息时，每 %d 小时汇总发送一次。" % hours)
    lines.append("在线看板：%s" % board)
    lines.append("发送时间：%s" % now_s)
    return title, "\n".join(lines)


class Notifier:
    def __init__(self, cfg_getter, db):
        self.cfg_getter = cfg_getter
        self.db = db

    # ---------------- 对外接口 ----------------
    def send_alert(self, alert, cfg=None):
        cfg = cfg or self.cfg_getter()
        title, body = format_alert(alert)
        return self.dispatch(
            title, body, level=int(alert.get("level") or 0), ref=str(alert.get("id") or ""),
            cfg=cfg, source=alert.get("source", ""), url=alert.get("url", ""),
        )

    def send_test(self, cfg=None):
        cfg = cfg or self.cfg_getter()
        title = "测试通知：家庭重要信息提示工具运行正常（70分）"
        body = ("这是一条测试通知。\n\n当工具发现对您德清家中两位 80 岁老人和两个 4 岁以下孩子重要、"
                "需要采取行动的信息时，会通过相同渠道提醒您。\n\n"
                "邮件渠道：默认每 4 小时汇总一次新增重点信息（仅在有新重点时发送）。\n\n"
                "信息来源：个人重要信息提示工具")
        return self.dispatch(title, body, level=70, ref="test", cfg=cfg, source="test", url="",
                             force_email=True)

    def send_email_digest(self, alerts, cfg=None, kind="digest"):
        """发送一封“新增重点信息”汇总邮件。返回 (ok, error, subject)。"""
        cfg = cfg or self.cfg_getter()
        em = ((cfg.get("notify") or {}).get("email")) or {}
        title, body = format_email_digest(alerts, cfg)
        msg_id = make_msgid(domain="personal-alert.local")
        ok, err = self._email(em, title, body, message_id=msg_id)
        if ok:
            try:
                self.db.add_email_map(msg_id, alerts, kind=kind, subject=title)
            except Exception:
                log.exception("邮件编号映射写入失败")
        self._log("email_digest", title, body, ok, err, "digest:%d" % len(alerts))
        return ok, err, title

    def dispatch(self, title, body, level=60, ref="", cfg=None, channels_only=None, source="", url="",
                 force_email=False):
        cfg = cfg or self.cfg_getter()
        n = cfg.get("notify") or {}
        results = {}
        want = (lambda name: channels_only is None or name in channels_only)

        if want("desktop") and n.get("desktop_popup", True):
            ok, err = self._popup(title, body, level, n)
            results["desktop"] = {"ok": ok, "error": err}
            self._log("desktop", title, body, ok, err, ref)

        if want("serverchan") and n.get("serverchan_key"):
            ok, err = self._serverchan(n["serverchan_key"], title, body)
            results["serverchan"] = {"ok": ok, "error": err}
            self._log("serverchan", title, body, ok, err, ref)

        if want("webhook") and n.get("webhook_url"):
            ok, err = self._webhook(n["webhook_url"], title, body, level, source, url)
            results["webhook"] = {"ok": ok, "error": err}
            self._log("webhook", title, body, ok, err, ref)

        em = n.get("email") or {}
        # 汇总模式（默认）：单条提醒不即时发邮件，由调度器每 N 小时把新增重点汇总成一封邮件；
        # 测试通知等显式 force_email=True 时立即发送。
        if want("email") and em.get("enabled") and em.get("smtp_host") and em.get("to") and \
                (force_email or not em.get("digest_mode", True)):
            msg_id = make_msgid(domain="personal-alert.local")
            ok, err = self._email(em, title, body, message_id=msg_id)
            results["email"] = {"ok": ok, "error": err, "message_id": msg_id}
            self._log("email", title, body, ok, err, ref)

        return results

    # ---------------- 各渠道实现 ----------------
    def _popup(self, title, body, level, n):
        if os.name != "nt":
            return False, "当前系统没有 Windows 桌面，跳过桌面弹窗"
        try:
            os.makedirs(TMP_DIR, exist_ok=True)
            fn = os.path.join(TMP_DIR, "popup_%d_%d.txt" % (os.getpid(), int(time.time() * 1000)))
            with open(fn, "w", encoding="utf-8") as f:
                f.write((body or "")[:1500])
            cmd = [
                _pythonw(), POPUP_SCRIPT,
                "--level", str(int(level)),
                "--title", (title or "重要提醒")[:120],
                "--body-file", fn,
                "--seconds", str(int(n.get("popup_seconds", 12) or 12)),
                "--sound", "1" if n.get("sound", True) else "0",
            ]
            creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            subprocess.Popen(
                cmd, creationflags=creationflags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return True, ""
        except Exception as e:
            log.warning("桌面弹窗启动失败: %r", e)
            return False, repr(e)

    def _serverchan(self, key, title, body):
        try:
            url = "https://sctapi.ftqq.com/%s.send" % key.strip()
            data = urlencode({"title": (title or "")[:100], "desp": (body or "")[:3500]}).encode("utf-8")
            resp = http.fetch(url, method="POST", data=data, timeout=15, retries=0,
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            if not resp.ok:
                return False, resp.error or ("HTTP %s" % resp.status)
            j = resp.json() or {}
            if int(j.get("code", -1)) == 0:
                return True, ""
            return False, str(j.get("message") or resp.text[:200])
        except Exception as e:
            return False, repr(e)

    def _webhook(self, url, title, body, level, source, link):
        try:
            payload = {
                "tool": "personal-alert",
                "title": title, "body": body, "level": int(level),
                "source": source, "url": link,
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            resp = http.fetch(url, method="POST", json_body=payload, timeout=15, retries=0)
            if resp.ok:
                return True, ""
            return False, resp.error or ("HTTP %s" % resp.status)
        except Exception as e:
            return False, repr(e)

    def _email(self, em, title, body, message_id=None):
        try:
            host = em["smtp_host"].strip()
            port = int(em.get("smtp_port") or 465)
            username = (em.get("username") or "").strip()
            password = em.get("password") or ""
            to_list = [x.strip() for x in re.split(r"[,;，；]", em.get("to") or "") if x.strip()]
            if not to_list:
                return False, "未填写收件人"
            msg = MIMEText(body or "", "plain", "utf-8")
            msg["Subject"] = Header((title or "重要提醒")[:120], "utf-8")
            msg["From"] = formataddr((str(Header("家庭信息预警", "utf-8")), username or "alert@localhost"))
            msg["To"] = ", ".join(to_list)
            # 标记为系统提醒邮件，邮件回复轮询会自动跳过它本身，避免把发出去的提醒当成用户回复
            msg["X-Personal-Alert"] = "1"
            if message_id:
                msg["Message-ID"] = message_id
                if username and "@" in username:
                    msg["Reply-To"] = username
            timeout = 20
            if em.get("use_ssl", True):
                server = smtplib.SMTP_SSL(host, port, timeout=timeout)
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)
                try:
                    server.starttls()
                except Exception:
                    pass
            try:
                if username:
                    server.login(username, password)
                server.sendmail(username or "alert@localhost", to_list, msg.as_string())
            finally:
                try:
                    server.quit()
                except Exception:
                    pass
            return True, ""
        except Exception as e:
            return False, "%s: %s" % (type(e).__name__, str(e)[:200])

    def _log(self, channel, title, body, ok, err, ref):
        try:
            self.db.add_notification(channel, title, body, ok, err, ref)
        except Exception:
            log.exception("通知日志写入失败")
