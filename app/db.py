# -*- coding: utf-8 -*-
"""SQLite 持久化：采集条目、预警记录、日历事件、通知日志、数据源状态、键值。"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from .config import DB_PATH


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    source TEXT,
    category TEXT,
    title TEXT,
    url TEXT,
    summary TEXT,
    published TEXT,
    fetched_at TEXT,
    rule_level INTEGER,
    rule_reason TEXT,
    payload TEXT,
    status TEXT DEFAULT 'new',
    attempts INTEGER DEFAULT 0,
    force_llm INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_source ON items(source);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT UNIQUE,
    source TEXT,
    category TEXT,
    title TEXT,
    url TEXT,
    level INTEGER,
    why TEXT,
    actions TEXT,
    urgency TEXT,
    deadline TEXT,
    created_at TEXT,
    event_date TEXT,
    notified INTEGER DEFAULT 0,
    read INTEGER DEFAULT 0,
    email_sent INTEGER DEFAULT 0,
    duplicate_of INTEGER DEFAULT 0,
    analyzed_by TEXT,
    rule_level INTEGER DEFAULT 0,
    extra TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_notified ON alerts(notified);

CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    title TEXT,
    last_run TEXT,
    last_ok TEXT,
    last_error TEXT,
    last_items INTEGER DEFAULT 0,
    last_new INTEGER DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    error_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    date TEXT,
    time TEXT,
    note TEXT,
    remind_days TEXT DEFAULT '30,14,7,3,1,0',
    source TEXT DEFAULT 'manual',
    created_at TEXT,
    UNIQUE(title, date)
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    channel TEXT,
    title TEXT,
    body TEXT,
    ok INTEGER,
    error TEXT,
    ref TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    finished_at TEXT,
    items_new INTEGER DEFAULT 0,
    alerts_new INTEGER DEFAULT 0,
    llm_ok INTEGER DEFAULT 0,
    note TEXT
);
"""


class DB:
    def __init__(self, path=DB_PATH):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        with self._lock:
            self._conn.executescript(SCHEMA)
            # 轻量迁移：旧库 alerts 表补充 email_sent 字段；items 表补充 force_llm 字段
            try:
                cols = [r[1] for r in self._conn.execute("PRAGMA table_info(alerts)").fetchall()]
                if "email_sent" not in cols:
                    self._conn.execute("ALTER TABLE alerts ADD COLUMN email_sent INTEGER DEFAULT 0")
                if "duplicate_of" not in cols:
                    self._conn.execute("ALTER TABLE alerts ADD COLUMN duplicate_of INTEGER DEFAULT 0")
                for col in ("decision", "event_key", "event_revision"):
                    if col not in cols:
                        self._conn.execute("ALTER TABLE alerts ADD COLUMN "+col+" TEXT DEFAULT ''")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_event_key ON alerts(event_key)")
                icols = [r[1] for r in self._conn.execute("PRAGMA table_info(items)").fetchall()]
                if "force_llm" not in icols:
                    self._conn.execute("ALTER TABLE items ADD COLUMN force_llm INTEGER DEFAULT 0")
            except Exception:
                pass
            self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:
                pass

    @contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _q(self, sql, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            rows = cur.fetchall()
            return [dict(r) for r in rows]

    def _x(self, sql, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur

    # ---------- kv ----------
    def get_kv(self, k, default=None):
        rows = self._q("SELECT v FROM kv WHERE k=?", (k,))
        return rows[0]["v"] if rows else default

    def set_kv(self, k, v):
        self._x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def incr_kv(self, k, n=1):
        with self._lock:
            try:
                cur = int(self.get_kv(k, "0")) + n
            except Exception:
                cur = n
            self.set_kv(k, cur)
            return cur

    # ---------- items ----------
    def add_item(self, item, recheck_changed=False):
        """插入新条目；已存在返回 False。"""
        with self._lock:
            cur = self._conn.execute(
                """INSERT OR IGNORE INTO items
                (id, source, category, title, url, summary, published, fetched_at,
                 rule_level, rule_reason, payload, status, attempts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    item["id"], item.get("source", ""), item.get("category", ""),
                    item.get("title", "")[:500], item.get("url", ""),
                    (item.get("summary") or "")[:4000], item.get("published", ""),
                    now_str(), int(item.get("rule_level") or 0),
                    item.get("rule_reason", ""),
                    json.dumps(item.get("payload") or {}, ensure_ascii=False),
                    "new",
                ),
            )
            inserted = cur.rowcount > 0
            if not inserted and recheck_changed:
                # Re-check a known article only when its listing content actually changes.
                cur = self._conn.execute(
                    "UPDATE items SET title=?,summary=?,published=?,status='new',attempts=0,force_llm=1 "
                    "WHERE id=? AND (title!=? OR summary!=?)",
                    (item.get("title","")[:500],(item.get("summary") or "")[:4000],item.get("published",""),
                     item["id"],item.get("title","")[:500],(item.get("summary") or "")[:4000]))
                inserted = cur.rowcount > 0
            self._conn.commit()
            return inserted

    def v2_verify_candidates(self):
        return self._q("SELECT i.id,i.url,i.source FROM items i JOIN alerts a ON a.item_id=i.id "
                       "WHERE i.status='analyzed' AND a.decision='VERIFY' AND i.attempts<3 "
                       "AND i.fetched_at<=datetime('now','localtime','-6 hours') "
                       "AND a.created_at>=datetime('now','localtime','-7 days') ORDER BY i.fetched_at LIMIT 30")

    def requeue_v2_verify(self,item_id):
        self._x("UPDATE items SET status='new',force_llm=1,attempts=attempts+1,fetched_at=? WHERE id=? AND status='analyzed'",
                (now_str(),item_id))

    def pending_items(self, limit=20):
        return self._q(
            "SELECT * FROM items WHERE status='new' ORDER BY rule_level DESC, fetched_at ASC LIMIT ?",
            (limit,),
        )

    def pending_count(self):
        rows = self._q("SELECT COUNT(*) AS c FROM items WHERE status='new'")
        return rows[0]["c"] if rows else 0

    def get_item(self, item_id):
        rows = self._q("SELECT * FROM items WHERE id=?", (item_id,))
        return rows[0] if rows else None

    def mark_item(self, item_id, status, bump_attempt=False):
        if bump_attempt:
            self._x("UPDATE items SET status=?, attempts=attempts+1 WHERE id=?", (status, item_id))
        else:
            self._x("UPDATE items SET status=? WHERE id=?", (status, item_id))

    def reset_stuck_items(self):
        """启动时把上次中断遗留的 analyzing 状态复位。"""
        self._x("UPDATE items SET status='new' WHERE status='analyzing'")

    # ---------- alerts ----------
    def save_alert(self, alert):
        """写入提醒；同一 item 已存在时更新分析结果并重置为未读/未通知（用于重新分析）。
        标记为同类重复（duplicate_of>0）的提醒直接视为已读/已通知/已发邮件，不重复打扰。"""
        dup = int(alert.get("duplicate_of") or 0)
        notified = 1 if dup else 0
        read = 1 if dup or alert.get("decision") in ("VERIFY","IGNORE") else 0
        email_sent = 1 if dup else 0
        exists = self._q("SELECT * FROM alerts WHERE item_id=?", (alert["item_id"],))
        if exists:
            old = exists[0]
            aid = old["id"]
            if alert.get("decision") and not dup:
                # Reanalysis is not another event. Only a changed, verified revision can
                # reset delivery; migrating legacy records must never replay old notifications.
                try:
                    old_source = json.loads(old.get("extra") or "{}").get("source_version")
                except (ValueError,AttributeError):
                    old_source = None
                new_source = (alert.get("extra") or {}).get("source_version")
                changed = bool(old_source and new_source and old_source != new_source and
                               old.get("event_revision") and alert.get("event_revision") and
                               old.get("event_revision") != alert.get("event_revision") and
                               alert.get("decision") in ("ALERT","NOTICE"))
                # On a genuine promotion from non-notifying state, allow the first notification.
                promoted = old.get("decision") in ("TRACK","VERIFY","IGNORE","DIGEST") and alert.get("decision") in ("ALERT","NOTICE")
                if not changed and not promoted:
                    notified, read, email_sent = old["notified"], old["read"], old["email_sent"]
            self._x(
                """UPDATE alerts SET source=?, category=?, title=?, url=?, level=?, why=?, actions=?,
                   urgency=?, deadline=?, event_date=?, notified=?, read=?, email_sent=?, duplicate_of=?,
                   analyzed_by=?, rule_level=?, extra=?, decision=?, event_key=?, event_revision=?
                   WHERE id=?""",
                (
                    alert.get("source", ""), alert.get("category", ""),
                    alert.get("title", "")[:500], alert.get("url", ""),
                    int(alert.get("level") or 0), alert.get("why", ""),
                    json.dumps(alert.get("actions") or [], ensure_ascii=False),
                    alert.get("urgency", ""), alert.get("deadline", ""),
                    alert.get("event_date", ""), notified, read, email_sent, dup,
                    alert.get("analyzed_by", "rule"),
                    int(alert.get("rule_level") or 0),
                    json.dumps(alert.get("extra") or {}, ensure_ascii=False),
                    alert.get("decision",""), alert.get("event_key",""), alert.get("event_revision",""),
                    aid,
                ),
            )
            return aid
        cur = self._x(
            """INSERT INTO alerts
            (item_id, source, category, title, url, level, why, actions, urgency, deadline,
             created_at, event_date, notified, read, email_sent, duplicate_of, analyzed_by, rule_level, extra, decision, event_key, event_revision)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                alert["item_id"], alert.get("source", ""), alert.get("category", ""),
                alert.get("title", "")[:500], alert.get("url", ""),
                int(alert.get("level") or 0), alert.get("why", ""),
                json.dumps(alert.get("actions") or [], ensure_ascii=False),
                alert.get("urgency", ""), alert.get("deadline", ""),
                now_str(), alert.get("event_date", ""), notified, read, email_sent, dup,
                alert.get("analyzed_by", "rule"),
                int(alert.get("rule_level") or 0),
                json.dumps(alert.get("extra") or {}, ensure_ascii=False),
                alert.get("decision",""), alert.get("event_key",""), alert.get("event_revision",""),
            ),
        )
        return cur.lastrowid

    def _row_alert(self, r):
        d = dict(r)
        try:
            d["actions"] = json.loads(d.get("actions") or "[]")
        except Exception:
            d["actions"] = []
        try:
            d["extra"] = json.loads(d.get("extra") or "{}")
        except Exception:
            d["extra"] = {}
        return d

    def list_alerts(self, limit=100, only_unread=False, min_level=None, category=None,
                    exclude_duplicates=False, only_actionable=False, decisions=None):
        sql = "SELECT * FROM alerts WHERE 1=1"
        args = []
        if only_unread:
            sql += " AND read=0"
        if exclude_duplicates:
            sql += " AND COALESCE(duplicate_of,0)=0"
        if only_actionable:
            sql += " AND actions IS NOT NULL AND actions NOT IN ('[]','','null')"
        if decisions:
            sql += " AND decision IN (" + ",".join("?" for _ in decisions) + ")"
            args.extend(decisions)
        if min_level is not None:
            sql += " AND level>=?"
            args.append(int(min_level))
        if category:
            sql += " AND category=?"
            args.append(category)
        sql += " ORDER BY level DESC, id DESC LIMIT ?"
        args.append(int(limit))
        return [self._row_alert(r) for r in self._q(sql, args)]

    def get_alert(self, alert_id):
        rows = self._q("SELECT * FROM alerts WHERE id=?", (int(alert_id),))
        return self._row_alert(rows[0]) if rows else None

    def event_representatives(self, event_key, item_id):
        if not event_key:
            return []
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE event_key=? AND item_id!=? AND COALESCE(duplicate_of,0)=0 ORDER BY id DESC",
            (event_key,item_id))]

    def alerts_to_notify(self, threshold, v2=False):
        if v2:
            return [self._row_alert(r) for r in self._q(
                "SELECT * FROM alerts WHERE notified=0 AND decision IN ('ALERT','NOTICE') "
                "AND COALESCE(duplicate_of,0)=0 AND (deadline='' OR deadline>=date('now','localtime')) "
                "ORDER BY level DESC,id ASC LIMIT 20")]
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE notified=0 AND level>=? AND COALESCE(duplicate_of,0)=0 "
            "ORDER BY level DESC, id ASC LIMIT 20", (int(threshold),))]

    def v2_brief_items(self, limit=8):
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE notified=0 AND decision IN ('ALERT','NOTICE','DIGEST') "
            "AND COALESCE(duplicate_of,0)=0 AND source NOT IN ('nmc_weather','openmeteo') "
            "AND (deadline='' OR deadline>=date('now','localtime')) ORDER BY level DESC,id ASC LIMIT ?",
            (int(limit),))]

    def latest_weather(self):
        rows=self._q("SELECT * FROM alerts WHERE source IN ('nmc_weather','openmeteo') AND decision!='IGNORE' "
                     "AND created_at>=datetime('now','localtime','-48 hours') ORDER BY (title LIKE '%未来3天%') DESC,id DESC LIMIT 1")
        return self._row_alert(rows[0]) if rows else None

    def pending_notify_count(self):
        rows = self._q(
            "SELECT COUNT(*) AS c FROM alerts WHERE notified=0 AND read=0 AND COALESCE(duplicate_of,0)=0")
        return rows[0]["c"] if rows else 0

    def mark_alert_notified(self, alert_id):
        self._x("UPDATE alerts SET notified=1 WHERE id=?", (int(alert_id),))

    def mark_alert_read(self, alert_id, read=1):
        self._x("UPDATE alerts SET read=? WHERE id=?", (1 if read else 0, int(alert_id)))

    def mark_all_read(self):
        self._x("UPDATE alerts SET read=1 WHERE read=0")

    def requeue_rule_items(self, days=7):
        """把最近 N 天内由规则引擎评分的条目重新放入待分析队列（交给大模型重新分析）。"""
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._q(
            """SELECT DISTINCT a.item_id FROM alerts a
               WHERE a.analyzed_by IN ('rule', 'rule+llm_missing', 'rule_prescreen', 'rule_budget')
                 AND a.created_at >= ?""",
            (cutoff,),
        )
        ids = [r["item_id"] for r in rows if r.get("item_id") and not str(r["item_id"]).startswith("brief-")]
        if not ids:
            return 0
        with self._lock:
            for i in range(0, len(ids), 200):
                chunk = ids[i:i + 200]
                marks = ",".join("?" * len(chunk))
                # force_llm=1：用户主动触发重新分析时忽略预筛阈值，强制交给模型
                self._conn.execute(
                    "UPDATE items SET status='new', attempts=0, force_llm=1 WHERE id IN (%s)" % marks, chunk)
            self._conn.commit()
        return len(ids)

    def delete_alert(self, alert_id):
        self._x("DELETE FROM alerts WHERE id=?", (int(alert_id),))

    # ---------- 邮件摘要（每 N 小时汇总一次新重点） ----------
    def alerts_for_email(self, min_level, v2=False):
        """未通过邮件发送过、达到阈值的重点提醒（排除每日简报卡片与同类重复）。"""
        if v2:
            return [self._row_alert(r) for r in self._q(
                "SELECT * FROM alerts WHERE email_sent=0 AND decision IN ('ALERT','NOTICE') "
                "AND COALESCE(duplicate_of,0)=0 AND (deadline='' OR deadline>=date('now','localtime')) ORDER BY level DESC,id ASC")]
        rows = self._q(
            """SELECT * FROM alerts
               WHERE email_sent=0 AND level>=? AND COALESCE(duplicate_of,0)=0
                 AND category!='每日简报' AND source!='daily_brief' AND item_id NOT LIKE 'brief-%'
               ORDER BY level DESC, id ASC""",
            (int(min_level),),
        )
        return [self._row_alert(r) for r in rows]

    def recent_alerts_for_dedup(self, days=30, limit=800, include_duplicates=False):
        """取最近 N 天的提醒用于语义去重比对（默认只看未标重复的“代表”提醒）。"""
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        sql = ("SELECT * FROM alerts WHERE created_at>=? "
               "AND category!='每日简报' AND source!='daily_brief' AND item_id NOT LIKE 'brief-%'")
        args = [cutoff]
        if not include_duplicates:
            sql += " AND COALESCE(duplicate_of,0)=0"
        sql += " ORDER BY level DESC, id ASC LIMIT ?"
        args.append(int(limit))
        return [self._row_alert(r) for r in self._q(sql, args)]

    def mark_alert_duplicate(self, alert_id, duplicate_of):
        """标记为某个代表提醒的同类重复（已读/已通知/已发邮件，不再重复打扰）。"""
        self._x("UPDATE alerts SET duplicate_of=?, read=1, notified=1, email_sent=1 WHERE id=?",
                (int(duplicate_of), int(alert_id)))

    def clear_alert_duplicate(self, alert_id):
        self._x("UPDATE alerts SET duplicate_of=0 WHERE id=?", (int(alert_id),))

    def mark_alerts_email_sent(self, ids):
        ids = [int(x) for x in ids]
        if not ids:
            return
        with self._lock:
            for i in range(0, len(ids), 200):
                chunk = ids[i:i + 200]
                marks = ",".join("?" * len(chunk))
                self._conn.execute("UPDATE alerts SET email_sent=1 WHERE id IN (%s)" % marks, chunk)
            self._conn.commit()

    def mark_all_alerts_email_sent(self):
        self._x("UPDATE alerts SET email_sent=1 WHERE email_sent=0")

    def recent_alerts_since(self, since_str, min_level=0):
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE created_at>=? AND level>=? AND COALESCE(duplicate_of,0)=0 "
            "ORDER BY level DESC, id DESC",
            (since_str, int(min_level)),
        )]

    def last_notified_for(self, source, category, hours=3):
        """返回最近 N 小时内同 source+category 的最高已通知 level（用于冷却去重）。"""
        rows = self._q(
            """SELECT MAX(level) AS lvl FROM notifications n
               JOIN alerts a ON n.ref = CAST(a.id AS TEXT)
               WHERE n.channel NOT IN ('cooldown') AND n.ok=1 AND n.created_at >= datetime('now','localtime',?)
                 AND a.source=? AND a.category=?""",
            ("-%d hours" % int(hours), source, category),
        )
        return rows[0]["lvl"] if rows and rows[0]["lvl"] is not None else None

    # ---------- sources ----------
    def upsert_source(self, name, title=None, **fields):
        with self._lock:
            exists = self._q("SELECT name FROM sources WHERE name=?", (name,))
            if not exists:
                self._x("INSERT OR IGNORE INTO sources(name, title) VALUES(?,?)", (name, title or name))
            if title:
                self._x("UPDATE sources SET title=? WHERE name=?", (title, name))
            if fields:
                keys = ", ".join("%s=?" % k for k in fields)
                vals = list(fields.values()) + [name]
                self._x("UPDATE sources SET %s WHERE name=?" % keys, vals)

    def list_sources(self):
        return self._q("SELECT * FROM sources ORDER BY name")

    def source_success(self, name, title, items, new_count, latency_ms):
        self.upsert_source(
            name, title, last_run=now_str(), last_ok=now_str(), last_error="",
            last_items=int(items), last_new=int(new_count), latency_ms=int(latency_ms),
            error_count=0,
        )

    def source_failure(self, name, title, error, latency_ms=0):
        self.upsert_source(
            name, title, last_run=now_str(), last_error=str(error)[:500],
            latency_ms=int(latency_ms),
        )
        self._x("UPDATE sources SET error_count=error_count+1 WHERE name=?", (name,))

    # ---------- events ----------
    def list_events(self, include_past=False):
        if include_past:
            return self._q("SELECT * FROM events ORDER BY date ASC, id ASC")
        today = datetime.now().strftime("%Y-%m-%d")
        return self._q("SELECT * FROM events WHERE date>=? ORDER BY date ASC, id ASC", (today,))

    def add_event(self, title, date, time="", note="", remind_days="30,14,7,3,1,0", source="manual"):
        title = (title or "").strip()
        date = (date or "").strip()
        if not title or not date:
            raise ValueError("标题和日期不能为空")
        existing = self._q("SELECT id FROM events WHERE title=? AND date=?", (title, date))
        if existing:
            self._x("UPDATE events SET time=?, note=?, remind_days=?, source=? WHERE id=?",
                    (time, note, remind_days, source, existing[0]["id"]))
            return existing[0]["id"]
        cur = self._x(
            "INSERT INTO events(title,date,time,note,remind_days,source,created_at) VALUES(?,?,?,?,?,?,?)",
            (title, date, time, note, remind_days, source, now_str()),
        )
        return cur.lastrowid

    def delete_event(self, event_id):
        self._x("DELETE FROM events WHERE id=?", (int(event_id),))

    # ---------- notifications ----------
    def add_notification(self, channel, title, body, ok, error="", ref=""):
        self._x(
            "INSERT INTO notifications(created_at,channel,title,body,ok,error,ref) VALUES(?,?,?,?,?,?,?)",
            (now_str(), channel, (title or "")[:300], (body or "")[:3000], 1 if ok else 0, (error or "")[:500], str(ref or "")),
        )

    def list_notifications(self, limit=60):
        rows = self._q("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (int(limit),))
        rows.reverse()
        return rows

    # ---------- runs ----------
    def start_run(self):
        cur = self._x("INSERT INTO runs(started_at) VALUES(?)", (now_str(),))
        return cur.lastrowid

    def finish_run(self, run_id, items_new=0, alerts_new=0, llm_ok=0, note=""):
        self._x(
            "UPDATE runs SET finished_at=?, items_new=?, alerts_new=?, llm_ok=?, note=? WHERE id=?",
            (now_str(), int(items_new), int(alerts_new), int(llm_ok), str(note)[:500], int(run_id)),
        )

    def add_run(self, started_at, items_new=0, alerts_new=0, llm_ok=0, note=""):
        cur = self._x(
            "INSERT INTO runs(started_at, finished_at, items_new, alerts_new, llm_ok, note) VALUES(?,?,?,?,?,?)",
            (started_at or now_str(), now_str(), int(items_new), int(alerts_new), int(llm_ok), str(note)[:500]),
        )
        return cur.lastrowid

    def last_runs(self, limit=10):
        rows = self._q("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (int(limit),))
        rows.reverse()
        return rows

    def counts(self):
        a = self._q("SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN read=0 AND COALESCE(duplicate_of,0)=0 THEN 1 ELSE 0 END) AS unread, "
                    "SUM(CASE WHEN read=0 AND level>=60 AND COALESCE(duplicate_of,0)=0 THEN 1 ELSE 0 END) AS unread_important, "
                    "SUM(CASE WHEN COALESCE(duplicate_of,0)>0 THEN 1 ELSE 0 END) AS duplicates FROM alerts")
        i = self._q("SELECT COUNT(*) AS c FROM items")
        return {
            "alerts_total": a[0]["total"] or 0,
            "alerts_unread": a[0]["unread"] or 0,
            "alerts_unread_important": a[0]["unread_important"] or 0,
            "alerts_duplicates": a[0]["duplicates"] or 0,
            "items_total": i[0]["c"] or 0,
        }

    def prune_old(self, days=30):
        """清理过旧的已读提醒和已处理条目，避免数据库无限增长。"""
        cutoff = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._x("DELETE FROM alerts WHERE read=1 AND created_at < datetime(?, '-%d days')" % int(days), (cutoff,))
        self._x("DELETE FROM items WHERE fetched_at < datetime(?, '-%d days')" % int(days), (cutoff,))
        self._x("DELETE FROM notifications WHERE created_at < datetime(?, '-%d days')" % int(days), (cutoff,))
        self._x("DELETE FROM runs WHERE started_at < datetime(?, '-%d days')" % int(days), (cutoff,))
