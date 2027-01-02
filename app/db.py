# -*- coding: utf-8 -*-
"""SQLite 持久化：采集条目、预警记录、日历事件、通知日志、数据源状态、键值。"""
import json
import os
import re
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

-- Radar clues are not notification records. They persist independently of model/delivery.
CREATE TABLE IF NOT EXISTS hot_topics (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, norm TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    hint INTEGER NOT NULL DEFAULT 0, best_rank INTEGER NOT NULL DEFAULT 999,
    state TEXT NOT NULL DEFAULT 'new', kind TEXT DEFAULT '', reason TEXT DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_hot_pending ON hot_topics(state,next_at,last_seen);
CREATE TABLE IF NOT EXISTS hot_sightings (
    topic_id TEXT NOT NULL, board TEXT NOT NULL, first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL, best_rank INTEGER NOT NULL, PRIMARY KEY(topic_id,board)
);

CREATE TABLE IF NOT EXISTS hot_topic_links (
    topic_id TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY(topic_id,item_id)
);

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

-- 邮件回复评价：用户直接回复提醒邮件给出的“有用/没用/重复”反馈
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER DEFAULT 0,
    item_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    verdict INTEGER NOT NULL DEFAULT 0,
    label TEXT DEFAULT '',
    raw TEXT DEFAULT '',
    message_id TEXT DEFAULT '',
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback(created_at);

-- 发出的邮件与条目编号的对应关系（Message-ID -> 条目 id 列表），用于解析回复评价
CREATE TABLE IF NOT EXISTS email_maps (
    message_id TEXT PRIMARY KEY,
    kind TEXT DEFAULT '',
    subject TEXT DEFAULT '',
    alert_ids TEXT DEFAULT '[]',
    titles TEXT DEFAULT '[]',
    created_at TEXT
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

    # ---------- hot-list radar ----------
    def observe_hot(self, title, board, rank, now=None):
        from . import radar
        now = now or datetime.now()
        at = now.strftime("%Y-%m-%d %H:%M:%S")
        norm = radar.normalize(title)
        if not norm or board not in ("微博热搜", "百度热搜", "头条热榜", "抖音热榜"):
            return False
        rank = max(1,min(999,int(rank or 999)))
        key = radar.topic_key(title)
        with self._tx() as conn:
            old = conn.execute("SELECT * FROM hot_topics WHERE id=?",(key,)).fetchone()
            if old is None:
                cutoff=(now-timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
                recent=conn.execute("SELECT * FROM hot_topics WHERE last_seen>=? ORDER BY last_seen DESC LIMIT 800",(cutoff,)).fetchall()
                old=next((r for r in recent if radar.near_same(norm,r["norm"])),None)
            new = old is None
            if new:
                conn.execute("INSERT INTO hot_topics(id,title,norm,first_seen,last_seen,hint,best_rank) VALUES(?,?,?,?,?,?,?)",
                             (key,title[:200],norm,at,at,radar.hint(title),rank))
            else:
                key=old["id"]
                # A long absence can mean a new episode of the same headline. Never re-trigger from rank churn.
                if old["last_seen"] < (now-timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"):
                    conn.execute("UPDATE hot_topics SET state='new',attempts=0,next_at='',first_seen=?,kind='',reason='',best_rank=? WHERE id=?",(at,rank,key))
                    conn.execute("DELETE FROM hot_sightings WHERE topic_id=?",(key,))
                    conn.execute("DELETE FROM hot_topic_links WHERE topic_id=?",(key,))
                    new=True
                conn.execute("UPDATE hot_topics SET last_seen=?,best_rank=min(best_rank,?) WHERE id=?",(at,rank,key))
            conn.execute("INSERT INTO hot_sightings(topic_id,board,first_seen,last_seen,best_rank) VALUES(?,?,?,?,?) "
                         "ON CONFLICT(topic_id,board) DO UPDATE SET last_seen=excluded.last_seen,best_rank=min(best_rank,excluded.best_rank)",
                         (key,board,at,at,rank))
        return new

    def hot_candidates(self,state,now,limit=100,only_explore=False):
        at=now.strftime("%Y-%m-%d %H:%M:%S")
        cutoff=(now-timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        return self._q("SELECT t.*, (SELECT COUNT(*) FROM hot_sightings s WHERE s.topic_id=t.id) AS board_count "
                       "FROM hot_topics t WHERE t.state=? AND t.next_at<=? AND t.last_seen>=? "
                       + ("AND t.hint=0 " if only_explore else "") +
                       "ORDER BY t.hint DESC,t.best_rank ASC,t.first_seen ASC LIMIT ?",(state,at,cutoff,int(limit)))

    def hot_decision(self,topic_id,result,now):
        state="search" if result["decision"]=="SEARCH" else "ignore"
        self._x("UPDATE hot_topics SET state=?,kind=?,reason=?,attempts=0,next_at='' WHERE id=? AND state='new'",
                (state,result["kind"],result["reason"],topic_id))

    def hot_retry(self,topic_id,state,now,max_attempts):
        next_at=(now+timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        self._x("UPDATE hot_topics SET attempts=attempts+1, state=CASE WHEN attempts+1>=? THEN 'unverified' ELSE state END, next_at=? WHERE id=? AND state=?",
                (max_attempts,next_at,topic_id,state))

    def hot_wait(self,topic_id,item_ids,now):
        with self._tx() as conn:
            conn.execute("DELETE FROM hot_topic_links WHERE topic_id=?",(topic_id,))
            conn.executemany("INSERT OR IGNORE INTO hot_topic_links(topic_id,item_id) VALUES(?,?)",
                             [(topic_id,iid) for iid in item_ids])
            conn.execute("UPDATE hot_topics SET state='waiting',attempts=attempts+1,next_at=? WHERE id=? AND state='search'",
                         (now.strftime("%Y-%m-%d %H:%M:%S"),topic_id))

    def sync_hot_outcomes(self,now):
        """No search hit is itself verified. Retry boundedly if details failed or are tentative."""
        at=now.strftime("%Y-%m-%d %H:%M:%S")
        for topic in self._q("SELECT * FROM hot_topics WHERE state='waiting' ORDER BY next_at LIMIT 100"):
            rows=self._q("SELECT i.status,a.decision,a.extra FROM hot_topic_links l "
                         "LEFT JOIN items i ON l.item_id=i.id LEFT JOIN alerts a ON l.item_id=a.item_id WHERE l.topic_id=?",(topic["id"],))
            decisions=[r.get("decision") for r in rows]
            if any(d in ("ALERT","NOTICE","DIGEST") for d in decisions):
                self._x("UPDATE hot_topics SET state='done' WHERE id=?",(topic["id"],))
            elif any(r.get("status") in ("new","analyzing") for r in rows) and topic["next_at"] >= (now-timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"):
                continue
            elif topic["attempts"]<2:
                # Tentative or unverified results get a bounded second search for a material update.
                delay=12 if "TRACK" in decisions else 1
                self._x("UPDATE hot_topics SET state='search',next_at=? WHERE id=?",
                        ((now+timedelta(hours=delay)).strftime("%Y-%m-%d %H:%M:%S"),topic["id"]))
            else:
                self._x("UPDATE hot_topics SET state='unverified' WHERE id=?",(topic["id"],))

    def hot_stats(self):
        return {r["state"]:r["n"] for r in self._q("SELECT state,COUNT(*) n FROM hot_topics GROUP BY state")}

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

    def v2_brief_items(self, limit=8, exclude_knowledge=False, since=None):
        if since:
            # 早安简报：回看过去 24 小时的 ALERT/NOTICE 汇总（不要求未通知，08:00 时昨夜条目已发过也不影响回顾）
            return [self._row_alert(r) for r in self._q(
                "SELECT * FROM alerts WHERE created_at>=? AND decision IN ('ALERT','NOTICE') "
                "AND COALESCE(duplicate_of,0)=0 "
                "AND (deadline='' OR deadline>=date('now','localtime')) "
                "ORDER BY level DESC,id ASC LIMIT ?", (since, int(limit)))]
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE notified=0 AND decision IN ('ALERT','NOTICE','DIGEST') "
            "AND COALESCE(duplicate_of,0)=0 AND source NOT IN ('nmc_weather','openmeteo') "
            "AND (deadline='' OR deadline>=date('now','localtime')) "
            + ("AND decision!='DIGEST' " if exclude_knowledge else "") +
            "ORDER BY level DESC,id ASC LIMIT ?",(int(limit),))]

    def v2_brief_pending(self, since=None, limit=8):
        """早安简报推送队列：还没通过邮件发过的 ALERT/NOTICE（已紧急单独发过的不会再进来）。"""
        if not since:
            since = (datetime.now() - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE created_at>=? AND decision IN ('ALERT','NOTICE') "
            "AND COALESCE(duplicate_of,0)=0 AND email_sent=0 "
            "AND (deadline='' OR deadline>=date('now','localtime')) "
            "ORDER BY level DESC,id ASC LIMIT ?", (since, int(limit)))]

    def recent_sent_digest(self, days=30, limit=300):
        """最近 N 天已经通过精选邮件推送过的条目，用于跨天语义去重。"""
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE decision='DIGEST' AND email_sent=1 "
            "AND COALESCE(duplicate_of,0)=0 AND created_at>=? ORDER BY id DESC LIMIT ?",
            (cutoff, int(limit)))]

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

    def knowledge_for_email(self,limit=5):
        """Only current verified non-actionable representatives, no weather chatter/backfill."""
        return [self._row_alert(r) for r in self._q(
            "SELECT * FROM alerts WHERE email_sent=0 AND decision='DIGEST' AND event_key!='' "
            "AND COALESCE(duplicate_of,0)=0 AND source NOT IN ('nmc_weather','openmeteo','daily_brief') "
            "AND created_at>=datetime('now','localtime','-48 hours') "
            "AND (deadline='' OR deadline>=date('now','localtime')) ORDER BY created_at DESC,id DESC LIMIT ?",
            (int(limit),))]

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

    # ---------- 邮件回复评价闭环 ----------
    def add_email_map(self, message_id, alerts, kind="", subject=""):
        """记录一封已发邮件里每个编号对应的 alert id（按发出顺序，1 开始）。"""
        if not message_id:
            return
        ids, titles = [], []
        for a in alerts or []:
            if not isinstance(a, dict) or not a.get("id"):
                continue
            ids.append(int(a["id"]))
            titles.append(str(a.get("title") or "")[:160])
        self._x(
            "INSERT OR REPLACE INTO email_maps(message_id,kind,subject,alert_ids,titles,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (str(message_id), str(kind or ""), str(subject or "")[:200],
             json.dumps(ids), json.dumps(titles, ensure_ascii=False), now_str()),
        )

    def get_email_map(self, message_id):
        rows = self._q("SELECT * FROM email_maps WHERE message_id=?", (str(message_id or ""),))
        return self._email_map_row(rows[0]) if rows else None

    @staticmethod
    def _email_map_row(r):
        try:
            ids = json.loads(r.get("alert_ids") or "[]")
        except Exception:
            ids = []
        try:
            titles = json.loads(r.get("titles") or "[]")
        except Exception:
            titles = []
        out = dict(r)
        out["alert_ids"] = [int(x) for x in ids if str(x).isdigit()]
        out["titles"] = titles
        return out

    @staticmethod
    def _norm_subject(subject):
        s = str(subject or "").strip()
        for _ in range(4):
            s2 = re.sub(r"^(re|fw|fwd|回复|答复|转发)\s*[:：]\s*", "", s, flags=re.I).strip()
            if s2 == s:
                break
            s = s2
        return s

    def email_map_for_reply(self, message_ids, subject="", days=14):
        """按 In-Reply-To/References 精确匹配；找不到时用主题（去 Re: 前缀）+ 时间窗口兜底。"""
        for mid in message_ids or []:
            if not mid:
                continue
            m = self.get_email_map(mid)
            if m:
                return m
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._q(
            "SELECT * FROM email_maps WHERE created_at>=? ORDER BY created_at DESC, rowid DESC LIMIT 40",
            (cutoff,))
        want = self._norm_subject(subject)
        if want:
            for r in rows:
                if self._norm_subject(r.get("subject")) == want:
                    return self._email_map_row(r)
        return None

    def add_feedback(self, alert_id=0, item_id="", title="", verdict=0, label="", raw="", message_id=""):
        self._x(
            "INSERT INTO feedback(alert_id,item_id,title,verdict,label,raw,message_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (int(alert_id or 0), str(item_id or ""), str(title or "")[:200],
             int(verdict or 0), str(label or "")[:40], str(raw or "")[:2000],
             str(message_id or ""), now_str()),
        )

    def list_feedback(self, limit=60, verdict=None):
        if verdict is None:
            rows = self._q("SELECT * FROM feedback ORDER BY id DESC LIMIT ?", (int(limit),))
        else:
            rows = self._q("SELECT * FROM feedback WHERE verdict=? ORDER BY id DESC LIMIT ?",
                           (int(verdict), int(limit)))
        return rows

    def feedback_counts(self):
        rows = self._q("SELECT verdict, COUNT(*) AS c FROM feedback GROUP BY verdict")
        out = {"positive": 0, "negative": 0}
        for r in rows:
            if int(r.get("verdict") or 0) > 0:
                out["positive"] = int(r["c"])
            elif int(r.get("verdict") or 0) < 0:
                out["negative"] = int(r["c"])
        return out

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
        self._x("DELETE FROM hot_topics WHERE last_seen < datetime(?, '-%d days')" % int(days), (cutoff,))
        self._x("DELETE FROM hot_sightings WHERE topic_id NOT IN (SELECT id FROM hot_topics)")
        self._x("DELETE FROM hot_topic_links WHERE topic_id NOT IN (SELECT id FROM hot_topics)")
        self._x("DELETE FROM kv WHERE k LIKE 'radar:%' AND substr(k,-10)<date(?, '-30 days')",(cutoff,))
