# -*- coding: utf-8 -*-
"""24 小时值守调度：定时抓取信息源 → 去重入队 → 模型/规则分析 → 通知 → 日历与每日简报。"""
import logging
import threading
import time
from datetime import date, datetime, timedelta

from . import llm, rules, sources, policy, article, radar, feedback
from .db import now_str

log = logging.getLogger("alert.scheduler")

# 模型分析优先级：官方/本地/办理类信息优先于全国资讯与热榜，避免每日额度被 RSS 噪声在早上烧光
SOURCE_PRIORITY = {
    "nmc_alarm": 0, "ruankao_signup": 1, "nmc_weather": 2,
    "deqing_gov": 3, "huzhou_hrss": 4, "huzhou_gov": 5, "hzhr": 6, "wjw_hz": 7,
    "chinacdc": 8, "dqnews": 9, "ruankao": 10, "bing_search": 11, "hot_verify": 12,
    "news_rss": 20, "weibo_hot": 30, "hot_boards": 31,
}


def _parse_hhmm(s, default="00:00"):
    try:
        h, m = (s or default).split(":")[:2]
        return int(h), int(m)
    except Exception:
        h, m = default.split(":")
        return int(h), int(m)


def is_silent(now, cfg):
    th = cfg.get("thresholds") or {}
    sh, sm = _parse_hhmm(th.get("silent_start", "23:00"), "23:00")
    eh, em = _parse_hhmm(th.get("silent_end", "07:00"), "07:00")
    cur = now.hour * 60 + now.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start > end:  # 跨午夜
        return cur >= start or cur < end
    return start <= cur < end


class Scheduler(threading.Thread):
    def __init__(self, cfg, db, notifier):
        super().__init__(daemon=True, name="scheduler")
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.force_run = False
        self._last_source_run = {}  # name -> epoch
        self.started_at = now_str()
        self.heartbeat_at = ""
        self.in_tick = False
        self.last_tick_finished = ""
        self.llm_ok = None
        self.llm_last_error = ""
        self.llm_last_ok_at = ""
        self.llm_consecutive_fail = 0
        self._llm_fail_at = 0.0
        self.last_run_summary = {}
        self._last_radar_run = 0.0
        self._last_feedback_poll = 0.0
        # 重启后从数据库恢复“最近一次模型分析成功时间/错误”，看板可显示历史状态
        try:
            self.llm_last_ok_at = self.db.get_kv("llm_last_ok_at", "") or ""
            self.llm_last_error = self.db.get_kv("llm_last_error", "") or ""
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 控制
    # ------------------------------------------------------------------
    def request_run_now(self):
        self.force_run = True
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def run(self):
        log.info("值守调度线程启动")
        try:
            self.db.reset_stuck_items()
        except Exception:
            log.exception("reset_stuck_items 失败")
        try:
            if not policy.enabled(self.cfg.plain()):
                self.backfill_duplicates()
        except Exception:
            log.exception("语义去重回填失败")
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("tick 未捕获异常")
            self.wake_event.wait(timeout=12)
            self.wake_event.clear()
        log.info("值守调度线程结束")

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _source_interval(self, name, cfg):
        poll = int((cfg.get("schedule") or {}).get("poll_minutes", 10) or 10)
        base = max(120, poll * 60)
        if name == "nmc_alarm":
            return min(300, base)
        if name in policy.HOT_SOURCES and radar.enabled(cfg):
            try:
                return max(120,min(3600,int(((cfg.get("sources") or {}).get(name) or {}).get("interval",1800))))
            except (TypeError,ValueError):
                return 1800
        return base

    def tick(self):
        if self.in_tick:
            return
        self.in_tick = True
        try:
            cfg = self.cfg.plain()
            now = datetime.now()
            started_at = now_str()
            # 模型熔断 60 秒后半开重试
            if self.llm_consecutive_fail and (time.time() - self._llm_fail_at) >= 60:
                self.llm_consecutive_fail = 0
            src_cfg = cfg.get("sources") or {}
            force = self.force_run
            self.force_run = False
            due = []
            now_epoch = time.time()
            for name, spec in src_cfg.items():
                if not isinstance(spec, dict) or not spec.get("enabled", True):
                    continue
                fn = sources.SOURCE_FUNCS.get(name)
                if not fn:
                    continue
                last = self._last_source_run.get(name, 0)
                interval = self._source_interval(name, cfg)
                if force or (now_epoch - last) >= interval:
                    due.append(name)
            alerts_before = self.db.counts().get("alerts_total", 0)
            items_new_total = 0
            for name in due:
                if self.stop_event.is_set():
                    return
                self._last_source_run[name] = time.time()
                items_new_total += self.run_source(name, cfg)
            self._init_email_digest(cfg)
            self.process_pending(cfg)
            self.notify_new_alerts(cfg)
            self.check_events(cfg)
            self.check_daily_brief(cfg)
            self.check_email_digest(cfg)
            self.check_knowledge_email(cfg)
            self.check_email_feedback(cfg)
            # Radar is lower priority than ordinary official alerts and email delivery.
            if radar.enabled(cfg) and self._llm_ready(cfg) and not self._analyze_paused(cfg):
                if time.time()-self._last_radar_run >= radar.bounded(cfg,"run_minutes",2,120)*60:
                    self._last_radar_run=time.time()
                    try:
                        count=radar.run(self.db,cfg)
                        if count:
                            log.info("热点雷达：%d 条原文线索进入核验队列",count)
                    except Exception:
                        log.exception("热点雷达运行失败")
            self.maintenance(cfg)
            alerts_delta = max(0, self.db.counts().get("alerts_total", 0) - alerts_before)
            if due or items_new_total or alerts_delta:
                try:
                    self.db.add_run(started_at, items_new_total, alerts_delta,
                                    1 if self.llm_ok else 0, ("、".join(due) or "处理待分析队列")[:300])
                except Exception:
                    log.exception("运行记录写入失败")
            self.heartbeat_at = now_str()
            self.last_tick_finished = self.heartbeat_at
            try:
                self.db.set_kv("heartbeat", self.heartbeat_at)
            except Exception:
                pass
            # 每 10 分钟写一次心跳日志
            last_hb_log = getattr(self, "_last_hb_log", 0)
            if time.time() - last_hb_log >= 600:
                self._last_hb_log = time.time()
                c = self.db.counts()
                log.info("心跳 %s 待分析=%d 未读=%d 模型=%s",
                         self.heartbeat_at, self.db.pending_count(), c.get("alerts_unread", 0),
                         "正常" if self.llm_ok else ("降级/规则" if self.llm_ok is not None or not (cfg.get("api_key") or "").strip() else "未知"))
        finally:
            self.in_tick = False

    # ------------------------------------------------------------------
    # 抓取
    # ------------------------------------------------------------------
    def run_source(self, name, cfg=None):
        cfg = cfg or self.cfg.plain()
        spec = (cfg.get("sources") or {}).get(name) or {}
        title = spec.get("title") or name
        fn = sources.SOURCE_FUNCS.get(name)
        if not fn:
            return 0
        t0 = time.time()
        try:
            items = fn(cfg, self.db) or []
            # 同一轮内按 id 去重（页面上同一链接可能被提取多次）
            seen_ids = set()
            uniq = []
            for it in items:
                iid = it.get("id")
                if not iid or iid in seen_ids:
                    continue
                seen_ids.add(iid)
                uniq.append(it)
            items = uniq
            new_count = 0
            for it in items:
                if name in policy.HOT_SOURCES and radar.enabled(cfg):
                    payload=it.get("payload") or {}
                    if self.db.observe_hot(it["title"],payload.get("board",""),payload.get("rank",999)):
                        new_count+=1
                    continue
                if self.db.add_item(it, recheck_changed=policy.enabled(cfg) and name not in policy.STRUCTURED_SOURCES | policy.HOT_SOURCES | {"bing_search"}):
                    new_count += 1
                    payload = it.get("payload") or {}
                    for ev in payload.get("auto_events") or []:
                        try:
                            if ev.get("title") and ev.get("date"):
                                self.db.add_event(
                                    ev["title"], ev["date"], ev.get("time", ""), ev.get("note", ""),
                                    source=ev.get("source", "auto"),
                                )
                        except Exception:
                            log.exception("自动日历事件写入失败")
            latency = int((time.time() - t0) * 1000)
            self.db.source_success(name, title, len(items), new_count, latency)
            log.info("信息源 %s 完成：抓取 %d 条，新增 %d 条，%dms", name, len(items), new_count, latency)
            return new_count
        except Exception as e:
            latency = int((time.time() - t0) * 1000)
            self.db.source_failure(name, title, str(e)[:400], latency)
            log.warning("信息源 %s 失败（%dms）：%s", name, latency, str(e)[:300])
            return 0

    # ------------------------------------------------------------------
    # 分析队列
    # ------------------------------------------------------------------
    def _enrich(self, item, cfg):
        d = dict(item)
        d["source_title"] = (((cfg.get("sources") or {}).get(d.get("source")) or {}).get("title")
                             or d.get("source") or "")
        if policy.enabled(cfg) and d.get("source") not in policy.STRUCTURED_SOURCES | policy.HOT_SOURCES:
            d["article_text"] = article.fetch_detail(d.get("url") or "")[:8000]
        return d

    def note_llm_ok(self):
        """记录一次成功的模型调用（持久化最近成功时间，供看板/重启后显示）。"""
        self.llm_ok = True
        self.llm_last_error = ""
        self.llm_last_ok_at = now_str()
        try:
            self.db.set_kv("llm_last_ok_at", self.llm_last_ok_at)
            self.db.set_kv("llm_last_error", "")
        except Exception:
            pass

    def note_llm_error(self, err):
        self.llm_ok = False
        self.llm_last_error = str(err)[:300]
        try:
            self.db.set_kv("llm_last_error", self.llm_last_error)
        except Exception:
            pass

    def _llm_ready(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        llm_cfg = cfg.get("llm") or {}
        return bool(api_key) and bool(llm_cfg.get("enabled", True)) and self.llm_consecutive_fail < 2

    # 夜间暂停判：窗口内只抓不判，条目保持 new，等模型恢复后补跑
    def _analyze_paused(self, cfg):
        sch = (cfg.get("schedule") or {})
        s0 = str(sch.get("pause_analyze_start") or "").strip()
        e0 = str(sch.get("pause_analyze_end") or "").strip()
        if not s0 or not e0:
            return False
        now = datetime.now().strftime("%H:%M")
        if s0 <= e0:
            return s0 <= now < e0
        return now >= s0 or now < e0

    # 预筛：规则评分低于阈值不调用模型。热搜噪声大 → 门槛高；权威官方源 → 低门槛，几乎全部交给模型判断
    PRESCREEN_SOURCE_MIN = {
        "weibo_hot": 45, "hot_boards": 45,
        "deqing_gov": 15, "huzhou_hrss": 15, "huzhou_gov": 20, "ruankao": 15,
        "ruankao_signup": 55, "chinacdc": 25, "dqnews": 25, "hzhr": 30, "wjw_hz": 20,
        "news_rss": 55,
    }

    def process_pending(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        llm_cfg = cfg.get("llm") or {}
        max_per = int(llm_cfg.get("max_per_loop") or 20)
        batch_size = max(1, int(llm_cfg.get("batch_size") or 5))
        api_key = (cfg.get("api_key") or "").strip()
        configured = bool(api_key) and bool(llm_cfg.get("enabled", True))
        try:
            prescreen = max(0, min(100, int(llm_cfg.get("prescreen_min_level", 50))))
        except Exception:
            prescreen = 50
        try:
            daily_budget = max(0, int(llm_cfg.get("daily_budget", 120)))
        except Exception:
            daily_budget = 120
        if policy.enabled(cfg) and configured and not self._analyze_paused(cfg):
            for old in self.db.v2_verify_candidates():
                if policy.trust_url(old.get("url")) and old.get("source") not in policy.HOT_SOURCES:
                    self.db.requeue_v2_verify(old["id"])
        pending = self.db.pending_items(limit=500)
        if not pending:
            return
        if policy.enabled(cfg):
            direct = [it for it in pending if it.get("source") in policy.STRUCTURED_SOURCES]
            for it in direct:
                self._save_results([it],[policy.rule_result(it,rules.rule_analyze(dict(it)),cfg)],cfg)
            pending = [it for it in pending if it.get("source") not in policy.STRUCTURED_SOURCES]
            if not pending:
                return
        if self._analyze_paused(cfg):
            log.info("夜间暂停判（%s-%s）：%d 条待分析保留，醒来后补跑",
                     (cfg.get("schedule") or {}).get("pause_analyze_start"),
                     (cfg.get("schedule") or {}).get("pause_analyze_end"), len(pending))
            return

        # 每日模型分析预算（跨重启持久化）：超过后当天剩余条目直接规则归档，次日恢复
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            if self.db.get_kv("llm_budget_date") != today:
                self.db.set_kv("llm_budget_date", today)
                self.db.set_kv("llm_budget_used", "0")
            used_today = int(self.db.get_kv("llm_budget_used", "0") or 0)
        except Exception:
            used_today = 0

        # 近 30 天“代表提醒”（未标重复的），用于语义去重：一个月内意思相近的不重复提醒
        recent = self.db.recent_alerts_for_dedup(days=30, limit=120)
        dup_total = 0

        # 预筛选：只有规则评分达到门槛（或用户手动强制）的条目才送大模型；其余直接规则归档，节省算力
        candidates = []
        skipped = []
        for it in pending:
            src = it.get("source") or ""
            if prescreen <= 0:
                thr = 0
            else:
                thr = self.PRESCREEN_SOURCE_MIN.get(src, prescreen)
            if policy.enabled(cfg) and src in ("deqing_gov","huzhou_gov","dqnews","huzhou_hrss","hzhr","wjw_hz","chinacdc","ruankao"):
                thr = 0
            if policy.enabled(cfg) and src in ("bing_search","hot_verify") and policy.trust_url(it.get("url")):
                thr = 0
            force = bool(it.get("force_llm"))
            if policy.enabled(cfg) and src in policy.HOT_SOURCES and not force:
                skipped.append(it)
                continue
            if configured and (force or int(it.get("rule_level") or 0) >= thr):
                candidates.append(it)
            else:
                skipped.append(it)

        # 官方/本地/办理类优先分析；同为资讯时规则分高者优先
        if policy.enabled(cfg):
            candidates.sort(key=lambda it: (SOURCE_PRIORITY.get(it.get("source") or "", 50),
                                            -int(it.get("rule_level") or 0), it.get("fetched_at") or ""))

        # 1) 低价值 / 未达门槛条目：不调用模型（仍做规则级语义去重）
        for it in skipped:
            fb = rules.rule_analyze(dict(it))
            if configured:
                fb["analyzed_by"] = "rule_prescreen"
                # 预筛归档的条目不应因补充关键词打分反而升到通知线以上：封顶为该条原规则分
                try:
                    fb["level"] = min(int(fb.get("level") or 0), int(it.get("rule_level") or 0))
                except Exception:
                    pass
            try:
                dup_total += self._save_results([it], [fb], cfg, recent=recent)
                self.db.mark_item(it["id"], "analyzed")
            except Exception:
                log.exception("保存预筛条目失败 item=%s", it.get("id"))
        if skipped:
            budget_left = (daily_budget - used_today) if daily_budget > 0 else -1
            log.info("预筛完成：%d 条达到门槛送模型，%d 条低于门槛（%d 分）直接规则归档；今日模型预算剩余 %s 条",
                     len(candidates), len(skipped), prescreen, budget_left if budget_left >= 0 else "不限")

        # 2) 候选条目：受每轮上限 max_per_loop、每日预算 daily_budget 与按小时分摊限制
        # 按小时分摊：避免早上补跑把一天额度一次烧光，导致白天新来的官方公告无法分析
        hour_key = datetime.now().strftime("%Y-%m-%d-%H")
        hour_cap = 0
        used_hour = 0
        if daily_budget >= 32:
            hour_cap = max(batch_size, (daily_budget + 15) // 16)
            try:
                if self.db.get_kv("llm_hour_key") != hour_key:
                    self.db.set_kv("llm_hour_key", hour_key)
                    self.db.set_kv("llm_hour_used", "0")
                used_hour = int(self.db.get_kv("llm_hour_used", "0") or 0)
            except Exception:
                used_hour = 0
        cursor = 0
        processed = 0
        while processed < max_per and cursor < len(candidates):
            if self.stop_event.is_set():
                break
            if hour_cap and used_hour >= hour_cap:
                log.info("本小时模型分析额度已用完（%d 条/小时），剩余 %d 条候选保留待下次分析",
                         hour_cap, len(candidates) - cursor)
                break
            if daily_budget > 0:
                remaining_budget = daily_budget - used_today
                if remaining_budget <= 0:
                    if policy.enabled(cfg):
                        log.info("V2 模型预算已用完，剩余候选保留待下次分析")
                        break
                    rest = candidates[cursor:]
                    for it in rest:
                        fb = rules.rule_analyze(dict(it))
                        fb["analyzed_by"] = "rule_budget"
                        try:
                            dup_total += self._save_results([it], [fb], cfg, recent=recent)
                            self.db.mark_item(it["id"], "analyzed")
                        except Exception:
                            log.exception("保存预算归档条目失败 item=%s", it.get("id"))
                    log.info("今日模型分析预算（%d 条）已用完：%d 条候选改为规则归档，次日恢复",
                             daily_budget, len(rest))
                    break
            else:
                remaining_budget = batch_size
            take = min(batch_size, max_per - processed)
            if daily_budget > 0:
                take = min(take, remaining_budget)
            take = max(1, take)
            batch = candidates[cursor:cursor + take]
            cursor += len(batch)
            fallbacks = [rules.rule_analyze(dict(it)) for it in batch]
            results = None
            if self._llm_ready(cfg):
                enriched = [self._enrich(it, cfg) for it in batch]
                t0 = time.time()
                try:
                    # 把近 30 天已提醒过的代表主题 + 用户邮件评价反馈一起给模型
                    llm_cfg = cfg
                    try:
                        fb_text = feedback.prompt_text(self.db)
                        if fb_text:
                            llm_cfg = dict(cfg)
                            llm_cfg["_feedback_text"] = fb_text
                    except Exception:
                        llm_cfg = cfg
                    results, err = llm.analyze_batch(llm_cfg, enriched, fallbacks, recent=list(recent))
                except Exception as e:
                    results, err = None, repr(e)
                # 只要向模型发了请求就计入每日预算（成功/失败都算）
                used_today += len(batch)
                used_hour += len(batch)
                try:
                    self.db.set_kv("llm_budget_used", str(used_today))
                    self.db.set_kv("llm_hour_used", str(used_hour))
                except Exception:
                    pass
                if results is None:
                    self.llm_consecutive_fail += 1
                    self._llm_fail_at = time.time()
                    self.note_llm_error(err)
                    log.warning("模型分析失败（连续 %d 次）：%s", self.llm_consecutive_fail, self.llm_last_error)
                    results = fallbacks
                    if policy.enabled(cfg):
                        retry = [(it,fb) for it,fb in zip(batch,fallbacks) if int(it.get("attempts") or 0)<2]
                        retry_ids = {it["id"] for it,_ in retry}
                        for it,_ in retry:
                            self.db.mark_item(it["id"],"new",bump_attempt=True)
                        batch,results = ([it for it in batch if it["id"] not in retry_ids],
                                         [fb for it,fb in zip(batch,fallbacks) if it["id"] not in retry_ids])
                    dup_total += self._save_results(batch, results, cfg, recent=recent)
                    processed += len(batch) + (len(retry_ids) if policy.enabled(cfg) else 0)
                    if self.llm_consecutive_fail >= 2:
                        log.warning("模型连续失败，暂停调用并等待 60 秒后重试；本轮剩余条目留待下轮")
                        break
                    continue
                else:
                    self.llm_consecutive_fail = 0
                    self.note_llm_ok()
                    log.info("模型分析成功：%d 条，耗时 %.1fs（今日已用 %d/%s 条）",
                             len(batch), time.time() - t0, used_today,
                             daily_budget if daily_budget > 0 else "不限")
            else:
                if policy.enabled(cfg) and configured:
                    break
                results = fallbacks
            dup_total += self._save_results(batch, results, cfg, recent=recent)
            processed += len(batch)

        if dup_total:
            log.info("语义去重：最近 30 天内已有相近主题，合并了 %d 条重复提醒（不重复通知/不发邮件）", dup_total)

        # 未配置 API Key 时的状态提示
        if not configured:
            self.llm_ok = False
            if not self.llm_last_error:
                self.llm_last_error = "未配置 API Key（当前使用规则引擎评分），请在设置页填写"

    def backfill_duplicates(self, days=30):
        """对最近 N 天的历史提醒做一次语义去重回填：同主题/意思相近的只保留级别最高的一条，其余标记为重复。"""
        try:
            rows = self.db.recent_alerts_for_dedup(days=days, limit=1000, include_duplicates=True)
        except Exception:
            return 0
        rows = [a for a in rows if a.get("category") != "每日简报"
                and not str(a.get("item_id") or "").startswith("brief-")]
        rows.sort(key=lambda a: (-int(a.get("level") or 0), int(a.get("id") or 0)))
        kept = []
        newly = 0
        for a in rows:
            if int(a.get("duplicate_of") or 0) > 0:
                continue
            try:
                match = rules.find_duplicate(a.get("title") or "", a.get("category") or "",
                                             int(a.get("level") or 0), kept, a.get("source") or "")
            except Exception:
                match = None
            if match:
                self.db.mark_alert_duplicate(a["id"], match["id"])
                newly += 1
            else:
                kept.append({"id": a["id"], "item_id": a.get("item_id", ""), "title": a.get("title") or "",
                             "category": a.get("category") or "", "level": int(a.get("level") or 0),
                             "source": a.get("source") or "", "created_at": a.get("created_at") or ""})
        if newly:
            log.info("语义去重回填：最近 %d 天保留 %d 条代表提醒，合并 %d 条意思相近的重复提醒",
                     days, len(kept), newly)
        return newly

    def _save_results(self, batch, results, cfg, recent=None):
        """保存分析结果并做近 30 天语义去重判断；返回被判为重复的条数。"""
        if recent is None:
            recent = []
        dup_count = 0
        for item, res in zip(batch, results):
            try:
                v2 = policy.enabled(cfg)
                if v2 and not res.get("decision"):
                    res = policy.rule_result(item,res,cfg)
                payload = {}
                try:
                    import json as _json
                    payload = _json.loads(item.get("payload") or "{}")
                except Exception:
                    payload = {}
                title = res.get("title") or item.get("title") or ""
                category = res.get("category") or item.get("category") or rules.CAT_OTHER
                level = int(res.get("level") or 0)
                source = item.get("source", "")
                if v2:
                    dup_id = 0
                    for previous in self.db.event_representatives(res.get("event_key"),item["id"]):
                        if policy.duplicate_candidate(res,previous):
                            dup_id = previous["id"]
                            break
                    # 近 30 天语义去重：模型判断的 dup_of（必须是清单里的代表 id）+ 精选标题相似度兜底
                    cand_recent = [r for r in (recent or []) if r.get("item_id") != item["id"]]
                    valid_ids = set()
                    for r in cand_recent:
                        try:
                            valid_ids.add(int(r.get("id")))
                        except Exception:
                            pass
                    if not dup_id:
                        try:
                            cand = int(res.get("dup_of") or 0)
                        except (TypeError, ValueError):
                            cand = 0
                        if res.get("analyzed_by") == "llm" and cand > 0 and cand in valid_ids:
                            dup_id = cand
                    if not dup_id and res.get("decision") == "DIGEST":
                        try:
                            match = rules.find_duplicate(title, category, level, cand_recent, source)
                        except Exception:
                            match = None
                        if match:
                            try:
                                dup_id = int(match.get("id") or 0)
                            except Exception:
                                dup_id = 0
                else:
                    # 语义去重：优先采用模型判断的 dup_of；模型没给或规则评分条目则用规则主题/标题相似度兜底
                    cand_recent = [r for r in recent if r.get("item_id") != item["id"]]
                    valid_ids = set()
                    for r in cand_recent:
                        try:
                            valid_ids.add(int(r.get("id")))
                        except Exception:
                            pass
                    dup_id = 0
                    try:
                        cand = int(res.get("dup_of") or 0)
                    except Exception:
                        cand = 0
                    if res.get("analyzed_by") == "llm" and cand > 0 and cand in valid_ids:
                        dup_id = cand
                    if not dup_id:
                        try:
                            match = rules.find_duplicate(title, category, level, cand_recent, source)
                        except Exception:
                            match = None
                        if match:
                            try:
                                dup_id = int(match.get("id") or 0)
                            except Exception:
                                dup_id = 0
                alert = {
                    "item_id": item["id"],
                    "source": source,
                    "category": category,
                    "title": title,
                    "url": item.get("url", ""),
                    "level": level,
                    "why": res.get("why", ""),
                    "actions": res.get("actions") or [],
                    "urgency": res.get("urgency", ""),
                    "deadline": res.get("deadline", ""),
                    "event_date": payload.get("event_date", "") or (res.get("event") or {}).get("start",""),
                    "analyzed_by": res.get("analyzed_by", "rule"),
                    "rule_level": int(item.get("rule_level") or 0),
                    "duplicate_of": dup_id,
                    "decision": res.get("decision",""),
                    "event_key": res.get("event_key",""),
                    "event_revision": res.get("event_revision",""),
                    "extra": {
                        "event": res.get("event") or {},
                        "evidence": res.get("evidence",""),
                        "source_version": res.get("source_version",""),
                        "raw_level": int(res.get("raw_level") or 0),
                        "hot_topic": payload.get("hot_topic",""),
                        "hot_topic_id": payload.get("hot_topic_id",""),
                        "source_title": (((cfg.get("sources") or {}).get(item.get("source")) or {}).get("title")
                                         or ("热点原文核验" if item.get("source")=="hot_verify" else item.get("source")) or ""),
                        "rule_reason": item.get("rule_reason", ""),
                    },
                }
                aid = self.db.save_alert(alert)
                if dup_id:
                    dup_count += 1
                else:
                    # 新代表提醒加入比对列表，后续同批/下一批条目可与之去重
                    recent.append({
                        "id": aid, "item_id": item["id"], "title": title, "category": category,
                        "level": level, "source": source, "created_at": now_str(),
                    })
                # 软考/招聘信息中模型提取到的截止日期 → 自动加入日历
                dl = (alert.get("deadline") or "").strip()
                if dl and not dup_id and (not v2 or alert["decision"] in policy.PUSH | {"TRACK"}) and alert["category"] in (rules.CAT_EXAM, rules.CAT_JOB):
                    try:
                        d = date.fromisoformat(dl[:10])
                        today = date.today()
                        if today <= d <= today + timedelta(days=400):
                            self.db.add_event(
                                "【%s】%s" % (alert["category"], alert["title"][:40]),
                                d.strftime("%Y-%m-%d"), "", "来自：%s %s" % (alert["source"], alert["url"]),
                                source="auto:" + alert["source"],
                            )
                    except Exception:
                        pass
                self.db.mark_item(item["id"], "analyzed")
            except Exception:
                log.exception("保存分析结果失败 item=%s", item.get("id"))
                try:
                    self.db.mark_item(item["id"], "error")
                except Exception:
                    pass
        return dup_count

    # ------------------------------------------------------------------
    # 通知
    # ------------------------------------------------------------------
    def notify_new_alerts(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        th = cfg.get("thresholds") or {}
        threshold = int(th.get("notify", 60))
        silent_min = int(th.get("silent_min_level", 85))
        now = datetime.now()
        silent = is_silent(now, cfg)
        v2 = policy.enabled(cfg)
        alerts = self.db.alerts_to_notify(threshold, v2=v2)
        if not alerts:
            return
        sent = 0
        max_popups = 5
        for a in alerts:
            if silent and int(a.get("level") or 0) < silent_min:
                continue  # 静默时段保留，等早间简报
            last = None
            try:
                last = None if v2 else self.db.last_notified_for(a.get("source", ""), a.get("category", ""), hours=3)
            except Exception:
                last = None
            if last is not None and int(a.get("level") or 0) < int(last) + 10:
                # 同类 3 小时内已提醒且重要度没有明显提升 → 合并到看板，不重复弹窗
                self.db.mark_alert_notified(a["id"])
                self.db.add_notification("cooldown", a.get("title", ""), "同类信息 3 小时内已提醒，已合并到看板", True, "", str(a["id"]))
                continue
            if sent >= max_popups:
                continue  # 其余保留为未通知，下轮/早报继续处理
            try:
                delivery = self.notifier.send_alert(a, cfg)
                if v2 and (not isinstance(delivery,dict) or not any(isinstance(x,dict) and x.get("ok") for x in delivery.values())):
                    continue
                self.db.mark_alert_notified(a["id"])
                if v2 and isinstance(delivery,dict) and (delivery.get("email") or {}).get("ok"):
                    self.db.mark_alerts_email_sent([a["id"]])
                sent += 1
                log.info("已提醒 [%d分] %s", int(a.get("level") or 0), a.get("title", "")[:60])
            except Exception:
                log.exception("发送提醒失败 alert=%s", a.get("id"))

    # ------------------------------------------------------------------
    # 日历事件提醒
    # ------------------------------------------------------------------
    def check_events(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        now = datetime.now()
        silent = is_silent(now, cfg)
        today = now.date()
        try:
            events = self.db.list_events()
        except Exception:
            return
        for ev in events:
            try:
                d = date.fromisoformat((ev.get("date") or "")[:10])
            except Exception:
                continue
            days = (d - today).days
            if days < 0:
                continue
            remind = []
            for x in (ev.get("remind_days") or "30,14,7,3,1,0").replace("，", ",").split(","):
                x = x.strip()
                if x.isdigit():
                    remind.append(int(x))
            if not remind:
                remind = [30, 14, 7, 3, 1, 0]
            if days not in remind:
                continue
            key = "evt:%s:%s:%s" % (ev.get("id"), ev.get("date"), days)
            if self.db.get_kv(key):
                continue
            if silent and 80 < int((cfg.get("thresholds") or {}).get("silent_min_level", 85)):
                continue  # 静默时段暂缓，天亮后再提醒
            title = "日程提醒（%s）：%s" % ("今天" if days == 0 else "还有 %d 天" % days, ev.get("title", ""))
            body = "日期：%s %s\n%s" % (ev.get("date", ""), ev.get("time") or "", ev.get("note") or "")
            try:
                self.notifier.dispatch(title, "【日程提醒】\n" + body, level=80, ref="event:%s" % ev.get("id"), cfg=cfg)
                self.db.set_kv(key, "1")
                log.info("日程提醒已发送：%s", title)
            except Exception:
                log.exception("日程提醒发送失败")

    # ------------------------------------------------------------------
    # 每日早间简报
    # ------------------------------------------------------------------
    def check_daily_brief(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        th = cfg.get("thresholds") or {}
        brief = th.get("daily_brief") or "08:00"
        bh, bm = _parse_hhmm(brief, "08:00")
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if (now.hour * 60 + now.minute) < (bh * 60 + bm):
            return
        if self.db.get_kv("daily_brief_date") == today:
            return
        self.db.set_kv("daily_brief_date", today)
        try:
            self.send_daily_brief(today, now, cfg)
        except Exception:
            log.exception("每日简报生成失败")

    def send_daily_brief(self, today, now, cfg):
        th = cfg.get("thresholds") or {}
        threshold = int(th.get("notify", 60))
        since = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        v2 = policy.enabled(cfg)
        em=((cfg.get("notify") or {}).get("email") or {})
        separate_knowledge=bool(em.get("enabled") and em.get("knowledge_enabled",True) and em.get("smtp_host") and em.get("to") and em.get("password"))
        if v2:
            # 只推还没通过邮件发过的新增待办提醒；紧急单独发过、或昨天简报已发过的不会重复出现
            since48 = (now - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
            recent = self.db.v2_brief_pending(since=since48, limit=16)
        else:
            recent = self.db.recent_alerts_since(since, min_level=threshold)
        # 去重（按 item_id 与事件身份）
        seen = set()
        seen_events = set()
        items = []
        for a in recent:
            if a["item_id"] in seen:
                continue
            seen.add(a["item_id"])
            if v2:
                ekey = (a.get("event_key") or "").strip() or ("title:" + (a.get("title") or "")[:24])
                if ekey in seen_events:
                    continue
                seen_events.add(ekey)
            items.append(a)
        items = items[:8]
        if v2:
            # 用户只要“需要行动的 + 非常重要的”：把个人相关度很高的 DIGEST（安全/反诈/高危漏洞/健康/重大政策）
            # 合并进同一封早安简报，不再单独发“认知提升/每日精选”邮件
            try:
                min_score = int(em.get("brief_digest_min_score", policy.DIGEST_BRIEF_MIN_SCORE))
            except (TypeError, ValueError):
                min_score = policy.DIGEST_BRIEF_MIN_SCORE
            try:
                dig_limit = max(0, min(5, int(em.get("brief_digest_limit", 3))))
            except (TypeError, ValueError):
                dig_limit = 3
            dig_picked = []
            if dig_limit and len(items) < 8:
                try:
                    sent_recent = self.db.recent_sent_digest(days=30)
                except Exception:
                    sent_recent = []
                for a in self.db.knowledge_for_email(limit=60):
                    if len(dig_picked) >= dig_limit or len(items) + len(dig_picked) >= 8:
                        break
                    if a.get("item_id") in seen:
                        continue
                    if policy.digest_score(a) < min_score:
                        continue
                    try:
                        if rules.find_duplicate(str(a.get("title") or ""), str(a.get("category") or ""),
                                                int(a.get("level") or 0), sent_recent, str(a.get("source") or "")):
                            continue
                    except Exception:
                        pass
                    dig_picked.append(a)
                    seen.add(a.get("item_id"))
                items = items + dig_picked
        if v2 and not items:
            # 没有新的重要信息就不推送，也不写简报卡片；后台继续观察
            log.info("每日简报：无新增重要信息，不发送（%s）", today)
            return
        lines = ["【早安简报】%s" % today]
        lines.append("")
        # 今日天气
        try:
            weather = [self.db.latest_weather()] if v2 else self.db.list_alerts(limit=20, category=rules.CAT_FORECAST)
            weather = [w for w in weather if w]
            if weather:
                lines.append("■ 天气：" + weather[0]["title"])
                lines.append("")
        except Exception:
            pass
        if items:
            lines.append("■ %s（%d 条）" % ("需要行动 / 非常重要" if v2 else "过去 24 小时重要提醒", len(items)))
            for i, a in enumerate(items, 1):
                lab = {"ALERT": "非常重要", "NOTICE": "需要行动", "DIGEST": "非常重要"}.get(a.get("decision"), "") if v2 else ""
                if lab:
                    lines.append("%d. [%s·%s] %s" % (i, lab, a.get("category") or "综合", a["title"]))
                else:
                    lines.append("%d. [%d分·%s] %s" % (i, int(a["level"]), a["category"], a["title"]))
                if a.get("why"):
                    lines.append("   原因：" + a["why"][:160])
                acts = a.get("actions") or []
                if acts:
                    lines.append("   建议：" + str(acts[0])[:160])
            lines.append("")
        else:
            lines.append("■ 过去 24 小时暂无达到提醒阈值（%d 分）的重要信息。" % threshold)
            lines.append("")
        # 近 30 天日程
        try:
            evs = self.db.list_events()
            upcoming = []
            for ev in evs:
                try:
                    d = date.fromisoformat((ev.get("date") or "")[:10])
                except Exception:
                    continue
                days = (d - now.date()).days
                if 0 <= days <= 30:
                    upcoming.append((days, ev))
            if upcoming:
                lines.append("■ 近期日程")
                for days, ev in upcoming[:8]:
                    lines.append("- %s：%s（%s）" % (
                        "今天" if days == 0 else "还有 %d 天" % days, ev.get("title", ""),
                        (ev.get("date", "") + " " + (ev.get("time") or "")).strip()))
                lines.append("")
        except Exception:
            pass
        pending = self.db.alerts_to_notify(threshold, v2=v2)
        if pending:
            lines.append("（另有 %d 条未读提醒，请打开看板查看）" % len(pending))
        if v2 and items:
            lines.append("")
            lines.append("-" * 42)
            lines.append("【回复本邮件即可评价】直接回复，按编号写一行即可（可写多条），例如：")
            lines.append("  1 有用    2 没用    3 重复")
            lines.append("含义：有用=值得推；没用=不关心/无意义；重复=已经看过。评价会用于后续筛选。")
        body = "\n".join(lines)
        title = "早安简报 %s：%d 条重要提醒" % (today, len(items))

        # 推送到各通知渠道
        delivery = self.notifier.dispatch(title, body, level=55, ref="brief:" + today, cfg=cfg, source="daily_brief",
                                          force_email=True)  # 早安简报固定每天一封邮件，不受 digest_mode 抑制
        # 记录本次邮件编号与条目的对应关系，用户回复邮件即可按编号评价
        try:
            email_res = delivery.get("email") if isinstance(delivery, dict) else None
            mid = email_res.get("message_id") if isinstance(email_res, dict) else ""
            if mid and items:
                self.db.add_email_map(mid, items, kind="brief", subject=title)
        except Exception:
            log.exception("简报邮件编号映射写入失败")
        # 写入看板（一条简报卡片）
        try:
            self.db.save_alert({
                "item_id": "brief-" + today, "source": "daily_brief", "category": "每日简报",
                "title": title, "url": "", "level": 55, "why": body,
                "actions": [], "urgency": "早间简报", "deadline": "", "analyzed_by": "system",
                "rule_level": 0, "extra": {},
            })
            rows = self.db._q("SELECT id FROM alerts WHERE item_id=?", ("brief-" + today,))
            if rows:
                self.db.mark_alert_notified(rows[0]["id"])
        except Exception:
            log.exception("简报卡片写入失败")
        # 简报已涵盖所有待通知提醒，将其标记为已通知，避免随后重复弹窗
        covered = items if v2 else pending
        if v2 and (not isinstance(delivery,dict) or not any(isinstance(x,dict) and x.get("ok") for x in delivery.values())):
            covered = []
        if v2 and isinstance(delivery,dict) and (delivery.get("email") or {}).get("ok"):
            self.db.mark_alerts_email_sent([a["id"] for a in covered])
        for a in covered:
            try:
                self.db.mark_alert_notified(a["id"])
            except Exception:
                pass
        log.info("每日简报已发送：%s（%d 条）", today, len(items))

    # ------------------------------------------------------------------
    # 邮件摘要：仅在有新的重点信息时，每 N 小时（默认 4 小时）汇总发送一封
    # ------------------------------------------------------------------
    def _init_email_digest(self,cfg):
        em=((cfg.get("notify") or {}).get("email") or {})
        if not (em.get("enabled") and em.get("smtp_host") and em.get("to") and em.get("password")):
            return False
        if not self.db.get_kv("email_digest_init"):
            self.db.mark_all_alerts_email_sent()
            self.db.set_kv("email_digest_init",now_str())
            return True
        return False

    def check_knowledge_email(self,cfg=None):
        cfg=cfg or self.cfg.plain()
        em=((cfg.get("notify") or {}).get("email") or {})
        if not policy.enabled(cfg) or not em.get("knowledge_enabled",True) or not (
                em.get("enabled") and em.get("smtp_host") and em.get("to") and em.get("password")):
            return
        if self._init_email_digest(cfg):
            return
        now=datetime.now()
        today=now.strftime("%Y-%m-%d")
        mins=now.hour*60+now.minute
        h,m=_parse_hhmm(em.get("knowledge_time"),"18:00")
        after_time=mins>=h*60+m
        try:
            if time.time()<float(self.db.get_kv("knowledge_email_retry","0") or 0):
                return
        except ValueError:
            pass
        # 每日精选每天只发一封（到点后），不再白天凑批提前推；没有新内容或没有够格内容就不发
        if not after_time or self.db.get_kv("knowledge_email_date")==today:
            return
        limit=max(1,min(20,int(em.get("knowledge_limit",5))))
        candidates=self.db.knowledge_for_email(limit=80)
        if not candidates:
            self.db.set_kv("knowledge_email_date",today)
            log.info("每日精选：无新的已核实精选内容，不发送（%s）",today)
            return
        sent_recent=self.db.recent_sent_digest(days=30)
        picked=[]
        for a in candidates:
            try:
                if rules.find_duplicate(str(a.get("title") or ""),str(a.get("category") or ""),
                                        int(a.get("level") or 0),sent_recent,str(a.get("source") or "")):
                    continue  # 与近 30 天已推精选是同一主题，不重复推
            except Exception:
                pass
            if policy.digest_score(a) < policy.DIGEST_MIN_SCORE:
                continue  # 与个人/家庭无关的泛资讯不推
            picked.append(a)
        picked.sort(key=lambda a:(-policy.digest_score(a),-int(a.get("id") or 0)))
        picked=picked[:limit]
        if not picked:
            self.db.set_kv("knowledge_email_date",today)
            log.info("每日精选：%d 条候选均未达到个人相关重要度门槛，不发送（%s）",len(candidates),today)
            return
        try:
            ok,err,_=self.notifier.send_email_digest(picked,cfg)
        except Exception as e:
            ok,err=False,repr(e)
        if ok:
            self.db.mark_alerts_email_sent([a["id"] for a in picked])
            self.db.set_kv("knowledge_email_date",today)
            self.db.set_kv("knowledge_email_ts",str(time.time()))
            self.db.set_kv("knowledge_email_retry","0")
            log.info("每日精选已发送：%d 条（重要度最高 %d 分）",len(picked),policy.digest_score(picked[0]))
        else:
            self.db.set_kv("knowledge_email_retry",str(time.time()+600))
            log.warning("精选邮件发送失败：%s",str(err)[:200])

    def _send_priority_email(self,alerts,cfg):
        if not alerts:
            return
        try:
            if time.time()<float(self.db.get_kv("priority_email_retry","0") or 0):
                return
        except ValueError:
            pass
        try:
            ok,err,_=self.notifier.send_email_digest(alerts,cfg)
        except Exception as e:
            ok,err=False,repr(e)
        if ok:
            self.db.mark_alerts_email_sent([a["id"] for a in alerts])
            for a in alerts:
                self.db.mark_alert_notified(a["id"])
            self.db.set_kv("priority_email_retry","0")
        else:
            self.db.set_kv("priority_email_retry",str(time.time()+600))
            log.warning("紧急邮件发送失败：%s",str(err)[:200])

    def check_email_digest(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        n = cfg.get("notify") or {}
        em = n.get("email") or {}
        if not (em.get("enabled") and em.get("smtp_host") and em.get("to") and em.get("password")):
            return
        try:
            hours = max(1, min(48, int(em.get("digest_hours") or 4)))
        except Exception:
            hours = 4
        interval = hours * 3600
        if self._init_email_digest(cfg):
            return
        v2=policy.enabled(cfg)
        # Immediate mode: successful individual emails are marked above; recover failures
        # or previously silent items through the separately throttled email lane.
        if v2 and not em.get("digest_mode",True):
            unsent=self.db.alerts_for_email(0,v2=True)
            if is_silent(datetime.now(),cfg):
                unsent=[a for a in unsent if em.get("urgent_immediate",True) and policy.priority_email(a)]
            self._send_priority_email(unsent,cfg)
            return
        if v2 and em.get("urgent_immediate",True):
            self._send_priority_email([a for a in self.db.alerts_for_email(0,v2=True)
                                       if policy.priority_email(a)],cfg)
        if v2:
            # 汇总模式：只即时发紧急的（85+ 分或明后两天截止）；其余待办提醒留给每天早上的早安简报统一推送，
            # 不再每 4 小时发一封“重要信息”邮件，避免同一件事在简报/摘要/精选里重复出现。
            return
        try:
            last_ts = float(self.db.get_kv("email_digest_last_ts", "0") or 0)
        except Exception:
            last_ts = 0.0
        now_ts = time.time()
        if last_ts and (now_ts - last_ts) < interval:
            return
        threshold = int(((cfg.get("thresholds") or {}).get("notify", 60)))
        ml = em.get("min_level")
        try:
            min_level = int(ml) if ml is not None else threshold
        except Exception:
            min_level = threshold
        alerts = self.db.alerts_for_email(min_level, v2=v2)
        if v2 and em.get("urgent_immediate",True):
            alerts=[a for a in alerts if not policy.priority_email(a)]
        if not alerts:
            return  # 没有新的重点信息不发邮件
        try:
            ok, err, subject = self.notifier.send_email_digest(alerts, cfg)
        except Exception as e:
            ok, err, subject = False, repr(e), ""
        if ok:
            self.db.mark_alerts_email_sent([a["id"] for a in alerts])
            if v2:
                for a in alerts:
                    self.db.mark_alert_notified(a["id"])
            self.db.set_kv("email_digest_last_ts", str(now_ts))
            log.info("邮件摘要已发送：%d 条重点信息 -> %s（%s）", len(alerts), em.get("to"), subject)
        else:
            # 发送失败：约 10 分钟后重试（不标记已发，下次汇总仍包含这些条目）
            self.db.set_kv("email_digest_last_ts", str(now_ts - interval + 600))
            log.warning("邮件摘要发送失败：%s", str(err)[:300])

    # ------------------------------------------------------------------
    # 邮件回复评价闭环：读取用户回复 → 反馈落库 → 影响后续筛选
    # ------------------------------------------------------------------
    def check_email_feedback(self, cfg=None):
        cfg = cfg or self.cfg.plain()
        now_ts = time.time()
        if (now_ts - self._last_feedback_poll) < 180:
            return
        self._last_feedback_poll = now_ts
        try:
            n = feedback.check_replies_safe(cfg, self.db)
            if n:
                log.info("邮件评价：已记录 %d 条用户反馈，后续筛选会参考", n)
        except Exception:
            log.exception("邮件评价轮询失败")

    # ------------------------------------------------------------------
    # 清理与状态
    # ------------------------------------------------------------------
    def maintenance(self, cfg):
        today = datetime.now().strftime("%Y-%m-%d")
        if self.db.get_kv("last_prune_date") == today:
            return
        self.db.set_kv("last_prune_date", today)
        try:
            self.db.prune_old(days=30)
            # 清理临时目录里的旧文件
            import os
            from .config import TMP_DIR
            if os.path.isdir(TMP_DIR):
                cutoff = time.time() - 86400
                for fn in os.listdir(TMP_DIR):
                    p = os.path.join(TMP_DIR, fn)
                    try:
                        if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                            os.remove(p)
                    except Exception:
                        pass
        except Exception:
            log.exception("定期清理失败")

    def status(self):
        cfg = self.cfg.plain()
        nxt = []
        now_epoch = time.time()
        for name, spec in (cfg.get("sources") or {}).items():
            if not isinstance(spec, dict) or not spec.get("enabled", True):
                continue
            if name not in sources.SOURCE_FUNCS:
                continue
            last = self._last_source_run.get(name, 0)
            interval = self._source_interval(name, cfg)
            remain = 0 if last == 0 else max(0, int(interval - (now_epoch - last)))
            nxt.append({"name": name, "title": spec.get("title", name), "next_in_seconds": remain})
        nxt.sort(key=lambda x: x["next_in_seconds"])
        key = (cfg.get("api_key") or "").strip()
        return {
            "running": self.is_alive() and not self.stop_event.is_set(),
            "started_at": self.started_at,
            "heartbeat_at": self.heartbeat_at,
            "in_tick": self.in_tick,
            "last_tick_finished": self.last_tick_finished,
            "llm_configured": bool(key) and bool((cfg.get("llm") or {}).get("enabled", True)),
            "llm_ok": self.llm_ok,
            "llm_last_error": self.llm_last_error,
            "llm_last_ok_at": self.llm_last_ok_at,
            "pending_items": self.db.pending_count(),
            "hot_radar_enabled": radar.enabled(cfg),
            "hot_radar": self.db.hot_stats(),
            "next_sources": nxt[:4],
            "source_status": self.db.list_sources(),
            "counts": self.db.counts(),
            "feedback": self.db.feedback_counts(),
        }
