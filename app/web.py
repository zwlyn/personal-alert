# -*- coding: utf-8 -*-
"""本地 Web 看板与 JSON API（默认只监听 127.0.0.1）。"""
import json
import logging
import mimetypes
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import llm, rules
from .config import STATIC_DIR
from .db import now_str

log = logging.getLogger("alert.web")


class Ctx:
    def __init__(self, cfg, db, scheduler, notifier, stop_event, version="1.0.0"):
        self.cfg = cfg
        self.db = db
        self.scheduler = scheduler
        self.notifier = notifier
        self.stop_event = stop_event
        self.version = version


def _alert_public(a):
    extra = a.get("extra") or {}
    return {
        "id": a.get("id"),
        "item_id": a.get("item_id"),
        "source": a.get("source"),
        "source_title": extra.get("source_title") or a.get("source"),
        "category": a.get("category"),
        "title": a.get("title"),
        "url": a.get("url"),
        "level": a.get("level"),
        "why": a.get("why"),
        "actions": a.get("actions") or [],
        "urgency": a.get("urgency"),
        "deadline": a.get("deadline"),
        "event_date": a.get("event_date"),
        "created_at": a.get("created_at"),
        "notified": a.get("notified"),
        "read": a.get("read"),
        "duplicate_of": a.get("duplicate_of") or 0,
        "analyzed_by": a.get("analyzed_by"),
        "decision": a.get("decision",""),
        "evidence": extra.get("evidence",""),
    }


def make_handler(ctx):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PersonalAlert/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("HTTP %s", fmt % args)

        # ---------- 基础输出 ----------
        def _send_bytes(self, code, raw, ctype, extra=None):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _json(self, obj, code=200):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8")

        def _text(self, text, code=200, ctype="text/plain; charset=utf-8"):
            self._send_bytes(code, text.encode("utf-8"), ctype)

        def _read_json(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except Exception:
                n = 0
            if n <= 0 or n > 2 * 1024 * 1024:
                return {}
            raw = self.rfile.read(n)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _query(self):
            u = urlparse(self.path)
            return u.path, {k: v[-1] for k, v in parse_qs(u.query).items()}

        # ---------- GET ----------
        def do_GET(self):
            try:
                path, q = self._query()
                if path in ("/", "/index.html"):
                    return self._serve_static("index.html")
                if path.startswith("/static/"):
                    rel = unquote(path[len("/static/"):])
                    return self._serve_static(rel)
                if path == "/api/health":
                    return self._json({"ok": True, "time": now_str()})
                if path == "/api/state":
                    return self._api_state()
                if path == "/api/alerts":
                    return self._api_alerts(q)
                if path == "/api/config":
                    return self._json({"ok": True, "config": ctx.cfg.public()})
                if path == "/api/events":
                    return self._api_events_list()
                if path == "/api/notifications":
                    try:
                        limit = max(1, min(300, int(q.get("limit", 80))))
                    except Exception:
                        limit = 80
                    return self._json({"ok": True, "notifications": ctx.db.list_notifications(limit)})
                if path == "/api/runs":
                    return self._json({"ok": True, "runs": ctx.db.last_runs(15)})
                if path == "/api/sources":
                    return self._json({"ok": True, "sources": self._sources_merged()})
                return self._json({"ok": False, "error": "not found"}, 404)
            except Exception as e:
                log.exception("GET 处理失败 %s", self.path)
                return self._json({"ok": False, "error": str(e)[:300]}, 500)

        # ---------- POST ----------
        def do_POST(self):
            try:
                path, q = self._query()
                body = self._read_json()
                if path == "/api/config":
                    return self._api_config_save(body)
                if path == "/api/reanalyze":
                    return self._api_reanalyze(body)
                if path == "/api/test_llm":
                    return self._api_test_llm(body)
                if path == "/api/test_notify":
                    res = ctx.notifier.send_test()
                    return self._json({"ok": True, "results": res})
                if path == "/api/run_now":
                    ctx.scheduler.request_run_now()
                    return self._json({"ok": True, "message": "已触发立即检查，抓取和分析需要 10-60 秒，请稍后刷新"})
                if path == "/api/alerts/read_all":
                    ctx.db.mark_all_read()
                    return self._json({"ok": True})
                if path == "/api/analyze_text":
                    return self._api_analyze_text(body)
                if path == "/api/events":
                    return self._api_event_add(body)
                if path == "/api/shutdown":
                    ctx.stop_event.set()
                    return self._json({"ok": True, "message": "服务正在停止"})
                if path == "/api/reload_config":
                    ctx.cfg.reload()
                    return self._json({"ok": True, "config": ctx.cfg.public()})
                # /api/alerts/<id>/read | /api/alerts/<id>/delete | /api/events/<id>/delete
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "alerts":
                    try:
                        aid = int(parts[2])
                    except Exception:
                        return self._json({"ok": False, "error": "bad id"}, 400)
                    if parts[3] == "read":
                        ctx.db.mark_alert_read(aid, 1 if body.get("read", 1) else 0)
                        return self._json({"ok": True})
                    if parts[3] == "delete":
                        ctx.db.delete_alert(aid)
                        return self._json({"ok": True})
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "events" and parts[3] == "delete":
                    try:
                        eid = int(parts[2])
                    except Exception:
                        return self._json({"ok": False, "error": "bad id"}, 400)
                    ctx.db.delete_event(eid)
                    return self._json({"ok": True})
                return self._json({"ok": False, "error": "not found"}, 404)
            except Exception as e:
                log.exception("POST 处理失败 %s", self.path)
                return self._json({"ok": False, "error": str(e)[:300]}, 500)

        # ---------- 静态文件 ----------
        def _serve_static(self, rel):
            rel = rel.replace("\\", "/").lstrip("/")
            if ".." in rel.split("/"):
                return self._text("forbidden", 403)
            full = os.path.abspath(os.path.join(STATIC_DIR, rel))
            if not full.startswith(os.path.abspath(STATIC_DIR) + os.sep) and full != os.path.abspath(STATIC_DIR):
                return self._text("forbidden", 403)
            if not os.path.isfile(full):
                return self._text("not found", 404)
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            try:
                with open(full, "rb") as f:
                    raw = f.read()
            except Exception as e:
                return self._text("read error: %s" % e, 500)
            return self._send_bytes(200, raw, ctype)

        # ---------- API 实现 ----------
        def _sources_merged(self):
            cfg = ctx.cfg.plain()
            db_rows = {r["name"]: r for r in ctx.db.list_sources()}
            out = []
            for name, spec in (cfg.get("sources") or {}).items():
                row = db_rows.get(name) or {}
                out.append({
                    "name": name,
                    "title": spec.get("title", name),
                    "enabled": bool(spec.get("enabled", True)),
                    "last_run": row.get("last_run") or "",
                    "last_ok": row.get("last_ok") or "",
                    "last_error": row.get("last_error") or "",
                    "last_items": row.get("last_items") or 0,
                    "last_new": row.get("last_new") or 0,
                    "latency_ms": row.get("latency_ms") or 0,
                    "error_count": row.get("error_count") or 0,
                })
            return out

        def _api_state(self):
            cfg = ctx.cfg.public()
            st = ctx.scheduler.status()
            st["sources"] = self._sources_merged()
            st["config"] = {
                "notify_threshold": cfg["thresholds"]["notify"],
                "poll_minutes": cfg["schedule"]["poll_minutes"],
                "api_key_configured": cfg["api_key_configured"],
                "api_key_hint": cfg["api_key_hint"],
                "model": cfg["llm"]["model"],
                "base_url": cfg["llm"]["base_url"],
                "silent_start": cfg["thresholds"]["silent_start"],
                "silent_end": cfg["thresholds"]["silent_end"],
                "daily_brief": cfg["thresholds"]["daily_brief"],
            }
            return self._json({"ok": True, "version": ctx.version, "now": now_str(), "state": st})

        def _api_alerts(self, q):
            cfg = ctx.cfg.plain()
            threshold = int(cfg["thresholds"]["notify"])
            flt = q.get("filter", "important")
            try:
                limit = max(1, min(500, int(q.get("limit", 120))))
            except Exception:
                limit = 120
            only_unread = flt == "unread"
            only_actionable = flt == "actionable"
            exclude_dup = flt in ("important", "unread", "actionable")
            min_level = None
            v2 = bool((cfg.get("policy") or {}).get("enabled"))
            decisions = None
            if flt == "important":
                if v2:
                    decisions = ["ALERT","NOTICE"]
                else:
                    min_level = threshold
            elif flt == "actionable":
                min_level = 40
            if q.get("min_level"):
                try:
                    min_level = int(q["min_level"])
                except Exception:
                    pass
            category = q.get("category") or None
            alerts = ctx.db.list_alerts(
                limit=limit, only_unread=only_unread, min_level=min_level, category=category,
                exclude_duplicates=exclude_dup, only_actionable=only_actionable, decisions=decisions,
            )
            return self._json({
                "ok": True, "alerts": [_alert_public(a) for a in alerts],
                "threshold": threshold, "filter": flt, "now": now_str(),
            })

        def _api_config_save(self, body):
            patch = body.get("config") if isinstance(body.get("config"), dict) else body
            old_cfg = ctx.cfg.plain()
            old_key = (old_cfg.get("api_key") or "").strip()
            old_llm_on = bool((old_cfg.get("llm") or {}).get("enabled", True))
            # 不允许通过配置接口改监听地址/端口（需要重启生效，保持简单）
            new_cfg = ctx.cfg.update(patch)
            new_key = (new_cfg.get("api_key") or "").strip()
            new_llm_on = bool((new_cfg.get("llm") or {}).get("enabled", True))
            requeued = 0
            # 首次配置/更换 API Key 或重新启用模型时：把最近 7 天由规则引擎评分的条目重新交给模型分析
            if new_key and new_llm_on and (new_key != old_key or not old_llm_on):
                try:
                    requeued = ctx.db.requeue_rule_items(days=7)
                    if requeued:
                        ctx.scheduler.request_run_now()
                except Exception:
                    log.exception("重新排队失败")
            msg = "设置已保存"
            if requeued:
                msg = "设置已保存，已把最近 7 天由规则评分的 %d 条信息重新交给模型分析（约 1-3 分钟完成）" % requeued
            return self._json({"ok": True, "config": ctx.cfg.public(), "message": msg, "requeued": requeued})

        def _api_reanalyze(self, body):
            try:
                days = int(body.get("days", 7))
            except Exception:
                days = 7
            days = max(1, min(60, days))
            cfg = ctx.cfg.plain()
            if not (cfg.get("api_key") or "").strip() or not (cfg.get("llm") or {}).get("enabled", True):
                return self._json({"ok": False, "error": "尚未配置可用的 API Key 或模型未启用，无法用模型重新分析"}, 400)
            n = ctx.db.requeue_rule_items(days=days)
            if n:
                ctx.scheduler.request_run_now()
            return self._json({"ok": True, "requeued": n,
                               "message": ("已把最近 %d 天由规则评分的 %d 条信息重新交给模型分析，约 1-3 分钟完成" % (days, n))
                               if n else "最近 %d 天没有需要重新分析的规则评分条目" % days})

        def _api_test_llm(self, body):
            cfg = ctx.cfg.plain()
            tmp_key = (body.get("api_key") or "").strip()
            if tmp_key and tmp_key != "********":
                cfg["api_key"] = tmp_key
            base = body.get("base_url")
            if base:
                cfg["llm"]["base_url"] = base.strip()
            model = body.get("model")
            if model:
                cfg["llm"]["model"] = model.strip()
            ok, msg, meta = llm.test_connection(cfg)
            if ok:
                try:
                    ctx.scheduler.note_llm_ok()
                except Exception:
                    pass
            return self._json({"ok": ok, "message": msg, "meta": meta})

        def _api_analyze_text(self, body):
            text = (body.get("text") or "").strip()
            if not text:
                return self._json({"ok": False, "error": "请输入要分析的文本"}, 400)
            title = (body.get("title") or text[:60]).strip()
            item = {
                "id": "manual-test", "source": "manual", "source_title": "手动测试",
                "category": "", "title": title, "summary": text[:4000],
                "rule_level": 0, "rule_reason": "手动输入测试",
            }
            fb = rules.rule_analyze(item)
            cfg = ctx.cfg.plain()
            key = (cfg.get("api_key") or "").strip()
            if key and (cfg.get("llm") or {}).get("enabled", True):
                results, err = llm.analyze_batch(cfg, [item], [fb])
                if results:
                    r = results[0]
                    r["used_llm"] = r.get("analyzed_by") == "llm"
                    if r["used_llm"]:
                        try:
                            ctx.scheduler.note_llm_ok()
                        except Exception:
                            pass
                    return self._json({"ok": True, "result": r, "error": ""})
                try:
                    ctx.scheduler.note_llm_error(err)
                except Exception:
                    pass
                fb["used_llm"] = False
                return self._json({"ok": True, "result": fb, "error": err})
            fb["used_llm"] = False
            return self._json({"ok": True, "result": fb, "error": "未配置 API Key，以下为规则引擎结果"})

        def _api_events_list(self):
            events = ctx.db.list_events(include_past=True)
            today = now_str()[:10]
            for ev in events:
                ev["is_past"] = (ev.get("date") or "") < today
            return self._json({"ok": True, "events": events, "today": today})

        def _api_event_add(self, body):
            try:
                title = (body.get("title") or "").strip()
                date_val = (body.get("date") or "").strip()
                if not title or not date_val:
                    return self._json({"ok": False, "error": "标题和日期不能为空"}, 400)
                # 简单校验日期
                time.strptime(date_val[:10], "%Y-%m-%d")
                remind = body.get("remind_days")
                if isinstance(remind, list):
                    remind = ",".join(str(x) for x in remind)
                remind = str(remind or "30,14,7,3,1,0")
                remind = ",".join(x.strip() for x in remind.replace("，", ",").split(",") if x.strip().isdigit()) or "30,14,7,3,1,0"
                ctx.db.add_event(title[:120], date_val[:10], str(body.get("time") or "")[:10],
                                 str(body.get("note") or "")[:500], remind, "manual")
                return self._json({"ok": True})
            except ValueError:
                return self._json({"ok": False, "error": "日期格式应为 YYYY-MM-DD"}, 400)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 400)

    return Handler


class WebServer:
    def __init__(self, ctx, host="127.0.0.1", port=8765):
        self.ctx = ctx
        self.host = host
        self.port = int(port)
        handler = make_handler(ctx)
        self.httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="web", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
