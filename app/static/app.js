/* 家庭重要信息预警助手 前端逻辑（原生 JS，无第三方依赖） */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const val = (sel) => { const e = $(sel); return e ? e.value.trim() : ""; };
  const num = (sel, d) => { const v = parseFloat(val(sel)); return isFinite(v) ? v : d; };
  const chk = (sel) => { const e = $(sel); return !!(e && e.checked); };

  let currentFilter = "important";
  let lastState = null;
  let toastTimer = null;

  function toast(msg, bad) {
    const t = $("#toast");
    t.textContent = msg;
    t.className = "toast" + (bad ? " bad" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = "toast hidden"; }, 4200);
  }

  async function api(path, opts) {
    opts = opts || {};
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      throw new Error("无法连接本地服务：" + e.message);
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok || !data || data.ok === false) {
      throw new Error((data && data.error) || ("请求失败 HTTP " + res.status));
    }
    return data;
  }

  function fmtTime(s) {
    if (!s) return "";
    return String(s).replace("T", " ").slice(0, 16);
  }

  function analyzedLabel(by) {
    switch (by) {
      case "llm": return "AI 模型分析";
      case "rule": return "规则引擎评分";
      case "rule_prescreen": return "规则预筛（未调用模型）";
      case "rule_budget": return "规则兜底（超出每日模型额度）";
      case "rule+llm_missing": return "模型漏项，规则兜底";
      default: return "分析方式：" + (by || "");
    }
  }

  function levelClass(level) {
    level = Number(level) || 0;
    if (level >= 85) return "high";
    if (level >= 60) return "med";
    return "low";
  }

  function mk(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  /* ---------------- 顶部状态 ---------------- */
  function renderState(st) {
    lastState = st;
    const pillRun = $("#pillRun");
    if (st.running) {
      pillRun.textContent = "● 值守运行中";
      pillRun.className = "pill ok";
    } else {
      pillRun.textContent = "● 未运行";
      pillRun.className = "pill bad";
    }
    const pillLlm = $("#pillLlm");
    const lastOk = st.llm_last_ok_at ? fmtTime(st.llm_last_ok_at) : "";
    if (!st.llm_configured) {
      pillLlm.textContent = "模型：未配置 Key（规则引擎）";
      pillLlm.className = "pill warn";
      pillLlm.title = "";
    } else if (st.llm_ok === true) {
      pillLlm.textContent = "模型：正常" + (lastOk ? "（" + lastOk.slice(5) + "）" : "");
      pillLlm.className = "pill ok";
      pillLlm.title = "最近一次模型分析成功：" + lastOk;
    } else if (st.llm_ok === false) {
      pillLlm.textContent = "模型：异常（已降级/重试中）";
      pillLlm.className = "pill bad";
      pillLlm.title = st.llm_last_error || "";
    } else if (lastOk) {
      pillLlm.textContent = "模型：已配置（上次成功 " + lastOk.slice(5) + "）";
      pillLlm.className = "pill ok";
      pillLlm.title = "服务重启后还没有新的待分析信息；最近一次模型分析成功：" + lastOk;
    } else {
      pillLlm.textContent = "模型：待检测";
      pillLlm.className = "pill";
      pillLlm.title = "";
    }
    const pillHeart = $("#pillHeart");
    pillHeart.textContent = "心跳：" + (fmtTime(st.heartbeat_at) || "启动中…");
    pillHeart.className = "pill" + (st.running ? " ok" : " bad");

    const counts = st.counts || {};
    const badge = $("#unreadBadge");
    badge.textContent = counts.alerts_unread || 0;
    badge.className = "badge" + ((counts.alerts_unread || 0) === 0 ? " zero" : "");

    const notice = $("#llmNotice");
    if (!st.llm_configured) {
      notice.textContent = "尚未配置模型 API Key：当前使用本地规则引擎评分（仍可提醒）。请在“设置”中填写 API Key 以启用 qwen 模型深度分析。";
    } else if (st.llm_ok === false && st.llm_last_error) {
      notice.textContent = "模型调用最近失败：" + st.llm_last_error + "（已自动用规则引擎兜底，稍后自动重试）";
    } else {
      notice.textContent = "";
    }
    renderSources(st.sources || []);
    renderOverview(st);
  }

  async function refreshState() {
    try {
      const data = await api("/api/state");
      renderState(data.state);
    } catch (e) {
      const pillRun = $("#pillRun");
      pillRun.textContent = "● 无法连接服务";
      pillRun.className = "pill bad";
    }
  }

  /* ---------------- 提醒列表 ---------------- */
  function renderAlerts(data) {
    const list = $("#alertsList");
    list.innerHTML = "";
    const alerts = data.alerts || [];
    $("#alertsEmpty").classList.toggle("hidden", alerts.length > 0);
    if (!alerts.length) {
      $("#alertsEmpty").textContent = currentFilter === "all"
        ? "还没有分析记录。点击“立即检查”抓取最新信息。"
        : (currentFilter === "unread" ? "没有未读提醒。"
          : (currentFilter === "actionable" ? "暂无带行动建议的提醒。"
            : "暂无达到提醒阈值的提醒。可切换到“全部已分析”查看。"));
      return;
    }
    for (const a of alerts) list.appendChild(renderAlertCard(a));
  }

  function renderAlertCard(a) {
    const level = Number(a.level) || 0;
    const card = mk("article", "card lv-" + levelClass(level) + (a.read ? " read" : ""));

    const head = mk("div", "card-head");
    const box = mk("div", "level-box");
    const decisionLabel = {ALERT:"预警",NOTICE:"机会",TRACK:"跟踪",DIGEST:"简报",VERIFY:"核实",IGNORE:"归档"};
    box.appendChild(mk("b", "", decisionLabel[a.decision] || level));
    box.appendChild(mk("span", "", a.decision ? "情报" : "分"));
    head.appendChild(box);

    const wrap = mk("div", "card-title-wrap");
    wrap.appendChild(mk("h3", "card-title", a.title || "(无标题)"));
    const chips = mk("div", "card-chips");
    chips.appendChild(mk("span", "chip", a.category || "综合"));
    if (a.urgency) {
      const uc = level >= 85 ? "urg-high" : (level >= 60 ? "urg-med" : "urg-low");
      chips.appendChild(mk("span", "chip " + uc, a.urgency));
    }
    if (a.event_date) chips.appendChild(mk("span", "chip", "日期 " + a.event_date));
    if (a.duplicate_of) chips.appendChild(mk("span", "chip", "同一事件重复（与 #" + a.duplicate_of + " 合并）"));
    if (a.read) chips.appendChild(mk("span", "chip read-chip", "已读"));
    wrap.appendChild(chips);
    const meta = mk("div", "card-meta");
    meta.appendChild(mk("span", "", "提醒时间：" + fmtTime(a.created_at)));
    meta.appendChild(mk("span", "", "来源：" + (a.source_title || a.source || "未知")));
    meta.appendChild(mk("span", "", analyzedLabel(a.analyzed_by)));
    if (a.deadline) meta.appendChild(mk("span", "", "截止/日期：" + a.deadline));
    wrap.appendChild(meta);
    head.appendChild(wrap);
    card.appendChild(head);

    if (a.why) {
      if (a.category === "每日简报") {
        card.appendChild(mk("pre", "brief-body", a.why));
      } else {
        card.appendChild(mk("p", "card-why", a.why));
      }
    }

    if (a.evidence) card.appendChild(mk("p", "card-why", "原文依据：" + a.evidence));
    const acts = Array.isArray(a.actions) ? a.actions : [];
    if (acts.length) {
      const ol = mk("ol", "card-actions");
      for (const act of acts) ol.appendChild(mk("li", "", act));
      card.appendChild(ol);
    }

    const foot = mk("div", "card-foot");
    if (a.url) {
      const link = mk("a", "", "查看原文 →");
      link.href = a.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      foot.appendChild(link);
    } else {
      foot.appendChild(mk("span", "muted", ""));
    }
    const btn = mk("button", "", a.read ? "标为未读" : "标为已读");
    btn.addEventListener("click", async () => {
      try {
        await api("/api/alerts/" + a.id + "/read", { method: "POST", body: { read: a.read ? 0 : 1 } });
        await refreshAlerts();
        await refreshState();
      } catch (e) { toast(e.message, true); }
    });
    foot.appendChild(btn);
    card.appendChild(foot);
    return card;
  }

  async function refreshAlerts() {
    try {
      const data = await api("/api/alerts?filter=" + encodeURIComponent(currentFilter) + "&limit=150");
      renderAlerts(data);
    } catch (e) {
      $("#alertEmpty");
      toast("刷新提醒失败：" + e.message, true);
    }
  }

  /* ---------------- 日历 ---------------- */
  async function refreshEvents() {
    try {
      const data = await api("/api/events");
      const wrap = $("#eventsList");
      wrap.innerHTML = "";
      const events = data.events || [];
      if (!events.length) {
        wrap.appendChild(mk("p", "muted", "暂无日程。可在下方添加软考、教师招聘等重要日期。"));
        return;
      }
      const today = new Date(data.today + "T00:00:00");
      for (const ev of events) {
        const row = mk("div", "event-row" + (ev.is_past ? " past" : ""));
        const d = new Date((ev.date || "") + "T00:00:00");
        const days = Math.round((d - today) / 86400000);
        const daysEl = mk("div", "days" + (days >= 0 && days <= 7 ? " soon" : ""),
          ev.is_past ? "已过去" : (days === 0 ? "就是今天" : "还有 " + days + " 天"));
        row.appendChild(daysEl);
        const main = mk("div", "ev-main");
        main.appendChild(mk("div", "ev-title", ev.title));
        const sub = mk("div", "ev-note", (ev.date || "") + (ev.time ? " " + ev.time : "") + " · 提醒天数：" + (ev.remind_days || ""));
        main.appendChild(sub);
        if (ev.note) main.appendChild(mk("div", "ev-note", ev.note));
        row.appendChild(main);
        const del = mk("button", "", "删除");
        del.addEventListener("click", async () => {
          if (!confirm("删除日程：" + ev.title + "？")) return;
          try {
            await api("/api/events/" + ev.id + "/delete", { method: "POST", body: {} });
            await refreshEvents();
          } catch (e) { toast(e.message, true); }
        });
        row.appendChild(del);
        wrap.appendChild(row);
      }
    } catch (e) { toast("加载日程失败：" + e.message, true); }
  }

  $("#eventForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      const body = {
        title: val("#ev_title"), date: val("#ev_date"), time: val("#ev_time"),
        remind_days: val("#ev_remind"), note: val("#ev_note"),
      };
      if (!body.title || !body.date) { toast("请填写标题和日期", true); return; }
      await api("/api/events", { method: "POST", body });
      $("#ev_title").value = ""; $("#ev_note").value = "";
      toast("日程已添加");
      await refreshEvents();
    } catch (e) { toast(e.message, true); }
  });

  /* ---------------- 设置 ---------------- */
  function lines(text) {
    return String(text || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  }
  function familyToText(fam) {
    return (fam || []).map(f => [f.role || "", f.count === undefined ? "" : f.count, f.age || "", f.note || ""].join(" | ")).join("\n");
  }
  function textToFamily(text) {
    return lines(text).map(line => {
      const p = line.split(/\s*[|｜]\s*/);
      if (p.length >= 3) {
        return { role: p[0], count: isNaN(Number(p[1])) ? p[1] : Number(p[1]), age: p[2], note: p[3] || "" };
      }
      return { role: line, count: 1, age: "", note: "" };
    }).filter(x => x.role);
  }

  function fillConfig(cfg) {
    $("#api_key").value = "";
    $("#api_key").placeholder = cfg.api_key_configured ? ("已配置（" + (cfg.api_key_hint || "已保存") + "），留空表示不修改") : "尚未配置，请输入 API Key";
    $("#apiKeyHint").textContent = cfg.api_key_configured
      ? "API Key 已保存在本机 config.json（" + (cfg.api_key_hint || "") + "）。留空保存不会覆盖。"
      : "尚未配置 API Key。未配置时使用规则引擎评分，配置后由 qwen 模型分析。";
    $("#base_url").value = cfg.llm.base_url || "";
    $("#model").value = cfg.llm.model || "";
    $("#max_per_loop").value = cfg.llm.max_per_loop;
    $("#timeout").value = cfg.llm.timeout;
    $("#batch_size").value = cfg.llm.batch_size;
    $("#prescreen_min_level").value = (cfg.llm.prescreen_min_level === undefined || cfg.llm.prescreen_min_level === null) ? 50 : cfg.llm.prescreen_min_level;
    $("#daily_budget").value = cfg.llm.daily_budget || 120;
    $("#verify_ssl").checked = !!cfg.llm.verify_ssl;
    $("#llm_enabled").checked = !!cfg.llm.enabled;
    $("#disable_thinking").checked = cfg.llm.disable_thinking !== false;

    $("#notify_threshold").value = cfg.thresholds.notify;
    $("#poll_minutes").value = cfg.schedule.poll_minutes;
    $("#silent_start").value = cfg.thresholds.silent_start;
    $("#silent_end").value = cfg.thresholds.silent_end;
    $("#silent_min_level").value = cfg.thresholds.silent_min_level;
    $("#daily_brief").value = cfg.thresholds.daily_brief;
    $("#search_queries_per_loop").value = cfg.schedule.search_queries_per_loop;
    $("#max_age_days").value = (cfg.filters && cfg.filters.max_age_days) || 30;

    $("#desktop_popup").checked = !!cfg.notify.desktop_popup;
    $("#sound").checked = !!cfg.notify.sound;
    $("#popup_seconds").value = cfg.notify.popup_seconds;
    $("#serverchan_key").value = "";
    $("#serverchan_key").placeholder = cfg.notify.serverchan_configured ? "已配置（留空表示不修改）" : "留空表示不使用";
    $("#webhook_url").value = cfg.notify.webhook_url || "";
    const em = cfg.notify.email || {};
    $("#email_enabled").checked = !!em.enabled;
    $("#smtp_host").value = em.smtp_host || "";
    $("#smtp_port").value = em.smtp_port || 465;
    $("#smtp_user").value = em.username || "";
    $("#smtp_pass").value = "";
    $("#smtp_pass").placeholder = em.password_configured ? "已配置（留空表示不修改）" : "";
    $("#email_to").value = em.to || "";
    $("#email_ssl").checked = em.use_ssl !== false;
    $("#email_digest_mode").checked = em.digest_mode !== false;
    $("#email_digest_hours").value = em.digest_hours || 4;
    $("#urgent_immediate").checked = em.urgent_immediate !== false;
    $("#knowledge_enabled").checked = em.knowledge_enabled !== false;
    $("#knowledge_time").value = em.knowledge_time || "18:00";
    $("#knowledge_limit").value = em.knowledge_limit || 5;
    const radar = (cfg.policy || {}).hot_radar || {};
    $("#radar_enabled").checked = radar.enabled !== false;
    $("#radar_interests").value = (radar.interests || []).join("\n");
    $("#email_min_level").value = (em.min_level === undefined || em.min_level === null) ? 60 : em.min_level;

    $("#location").value = (cfg.profile && cfg.profile.location) || "";
    $("#has_car").checked = !!(cfg.profile && cfg.profile.has_car);
    $("#family").value = familyToText(cfg.profile && cfg.profile.family);
    $("#concerns").value = ((cfg.profile && cfg.profile.concerns) || []).join("\n");
    $("#search_queries").value = (cfg.search_queries || []).join("\n");

    const box = $("#sourceToggles");
    box.innerHTML = "";
    const sources = cfg.sources || {};
    for (const name of Object.keys(sources)) {
      const s = sources[name] || {};
      const label = mk("label", "");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "source-toggle";
      cb.dataset.name = name;
      cb.checked = s.enabled !== false;
      label.appendChild(cb);
      label.appendChild(document.createTextNode(s.title || name));
      box.appendChild(label);
    }
  }

  function collectConfig() {
    const body = {
      api_key: val("#api_key"),
      llm: {
        base_url: val("#base_url"), model: val("#model"),
        max_per_loop: num("#max_per_loop", 20), timeout: num("#timeout", 120),
        batch_size: num("#batch_size", 5), verify_ssl: chk("#verify_ssl"), enabled: chk("#llm_enabled"),
        disable_thinking: chk("#disable_thinking"),
        prescreen_min_level: num("#prescreen_min_level", 50),
        daily_budget: num("#daily_budget", 120),
      },
      filters: {
        max_age_days: num("#max_age_days", 30),
      },
      thresholds: {
        notify: num("#notify_threshold", 60), silent_start: val("#silent_start"),
        silent_end: val("#silent_end"), silent_min_level: num("#silent_min_level", 85),
        daily_brief: val("#daily_brief"),
      },
      schedule: {
        poll_minutes: num("#poll_minutes", 10),
        search_queries_per_loop: num("#search_queries_per_loop", 3),
      },
      notify: {
        desktop_popup: chk("#desktop_popup"), sound: chk("#sound"),
        popup_seconds: num("#popup_seconds", 12),
        webhook_url: val("#webhook_url"),
        email: {
          enabled: chk("#email_enabled"), smtp_host: val("#smtp_host"),
          smtp_port: num("#smtp_port", 465), username: val("#smtp_user"),
          password: val("#smtp_pass"), to: val("#email_to"), use_ssl: chk("#email_ssl"),
          digest_mode: chk("#email_digest_mode"), digest_hours: num("#email_digest_hours", 4),
          min_level: num("#email_min_level", 60),
          urgent_immediate: chk("#urgent_immediate"), knowledge_enabled: chk("#knowledge_enabled"),
          knowledge_time: val("#knowledge_time"), knowledge_limit: num("#knowledge_limit", 5),
        },
      },
      profile: {
        location: val("#location"), has_car: chk("#has_car"),
        family: textToFamily(val("#family")), concerns: lines(val("#concerns")),
      },
      policy: {hot_radar: {enabled: chk("#radar_enabled"), interests: lines(val("#radar_interests"))}},
      search_queries: lines(val("#search_queries")),
      sources: {},
    };
    const sc = val("#serverchan_key");
    if (sc) body.notify.serverchan_key = sc;
    for (const cb of $$(".source-toggle")) {
      body.sources[cb.dataset.name] = { enabled: cb.checked };
    }
    return body;
  }

  async function loadConfig() {
    try {
      const data = await api("/api/config");
      fillConfig(data.config);
    } catch (e) { toast("加载设置失败：" + e.message, true); }
  }

  $("#settingsForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const msg = $("#saveMsg");
    msg.textContent = "保存中…";
    try {
      const body = collectConfig();
      const data = await api("/api/config", { method: "POST", body });
      fillConfig(data.config);
      msg.textContent = data.message ? (data.message + " · " + new Date().toLocaleTimeString()) : ("已保存 " + new Date().toLocaleTimeString());
      toast(data.requeued ? data.message : "设置已保存并立即生效");
      await refreshState();
      if (data.requeued) setTimeout(refreshAlerts, 5000);
    } catch (e) {
      msg.textContent = "保存失败：" + e.message;
      toast("保存失败：" + e.message, true);
    }
  });

  $("#btnTestLlm").addEventListener("click", async () => {
    const msg = $("#testLlmMsg");
    msg.textContent = "正在连接模型…";
    try {
      const data = await api("/api/test_llm", {
        method: "POST",
        body: {
          api_key: val("#api_key"), base_url: val("#base_url"), model: val("#model"),
        },
      });
      msg.textContent = data.message + (data.meta && data.meta.latency_ms ? ("（" + data.meta.latency_ms + " ms）") : "");
      toast(data.ok ? "模型连接成功" : ("模型连接失败：" + data.message), !data.ok);
    } catch (e) {
      msg.textContent = "测试失败：" + e.message;
      toast(e.message, true);
    }
  });

  $("#btnReanalyze").addEventListener("click", async () => {
    const msg = $("#reanalyzeMsg");
    if (!confirm("将把最近 7 天由规则引擎评分的信息重新交给大模型分析（约 1-3 分钟），可能弹出新的重要提醒。继续？")) return;
    msg.textContent = "正在提交…";
    try {
      const data = await api("/api/reanalyze", { method: "POST", body: { days: 7 } });
      msg.textContent = data.message;
      toast(data.message);
      checkLlmMode();
      refreshState();
      setTimeout(refreshAlerts, 6000);
      setTimeout(refreshAlerts, 25000);
      setTimeout(refreshAlerts, 60000);
    } catch (e) {
      msg.textContent = "失败：" + e.message;
      toast(e.message, true);
    }
  });

  function checkLlmMode() {
    // 分析后如果模型正常调用，看板顶部状态会自动更新；此处仅刷新状态
    refreshState();
  }

  $("#btnTestNotify").addEventListener("click", async () => {
    const msg = $("#testNotifyMsg");
    msg.textContent = "发送中…";
    try {
      const data = await api("/api/test_notify", { method: "POST", body: {} });
      const parts = Object.keys(data.results || {}).map(k => k + ":" + (data.results[k].ok ? "成功" : "失败 " + (data.results[k].error || "")));
      msg.textContent = parts.length ? parts.join("；") : "未启用任何通知渠道，请先保存设置";
      toast("测试通知已处理");
    } catch (e) {
      msg.textContent = "发送失败：" + e.message;
      toast(e.message, true);
    }
  });

  $("#manualForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = val("#manual_text");
    if (!text) { toast("请粘贴要分析的文本", true); return; }
    const msg = $("#manualMsg");
    msg.textContent = "分析中（模型可能需要几十秒）…";
    try {
      const data = await api("/api/analyze_text", {
        method: "POST", body: { title: val("#manual_title"), text },
      });
      msg.textContent = data.error ? ("提示：" + data.error) : "分析完成";
      renderManualResult(data.result);
    } catch (e) {
      msg.textContent = "分析失败：" + e.message;
      toast(e.message, true);
    }
  });

  function renderManualResult(r) {
    const box = $("#manualResult");
    box.innerHTML = "";
    box.classList.remove("hidden");
    if (!r) return;
    const box2 = mk("div", "card-head");
    const lb = mk("div", "level-box");
    lb.appendChild(mk("b", "", r.level));
    lb.appendChild(mk("span", "", "分"));
    box2.appendChild(lb);
    const tw = mk("div", "card-title-wrap");
    tw.appendChild(mk("h3", "card-title", r.title || ""));
    const chips = mk("div", "card-chips");
    chips.appendChild(mk("span", "chip", r.category || "综合"));
    chips.appendChild(mk("span", "chip", r.urgency || ""));
    chips.appendChild(mk("span", "chip", r.used_llm ? "AI 模型分析" : "规则引擎评分"));
    tw.appendChild(chips);
    box2.appendChild(tw);
    box.appendChild(box2);
    if (r.why) box.appendChild(mk("p", "card-why", r.why));
    const acts = r.actions || [];
    if (acts.length) {
      const ol = mk("ol");
      for (const a of acts) ol.appendChild(mk("li", "", a));
      box.appendChild(ol);
    }
    if (r.deadline) box.appendChild(mk("p", "muted", "截止/日期：" + r.deadline));
  }

  /* ---------------- 系统状态 ---------------- */
  function renderOverview(st) {
    const box = $("#sysOverview");
    if (!box) return;
    box.innerHTML = "";
    const rows = [
      ["运行状态", st.running ? "值守运行中" : "未运行"],
      ["启动时间", st.started_at || ""],
      ["最近心跳", st.heartbeat_at || ""],
      ["最近一轮完成", st.last_tick_finished || ""],
      ["待分析条目", String(st.pending_items || 0)],
      ["热点雷达", st.hot_radar_enabled ? "待筛 " + ((st.hot_radar || {}).new || 0) +
          " · 待检索 " + ((st.hot_radar || {}).search || 0) + " · 待正文核验 " + ((st.hot_radar || {}).waiting || 0) +
          " · 已覆盖 " + ((st.hot_radar || {}).done || 0) : "未启用"],
      ["未读提醒", String((st.counts || {}).alerts_unread || 0)],
      ["提醒总数", String((st.counts || {}).alerts_total || 0)],
      ["模型配置", st.llm_configured ? "已配置" : "未配置"],
      ["模型状态", st.llm_ok === true ? "正常" : (st.llm_ok === false ? ("异常：" + (st.llm_last_error || "")) : (st.llm_last_ok_at ? "已配置，暂无新的分析调用（上次成功：" + st.llm_last_ok_at + "）" : "待检测"))],
      ["最近模型成功", st.llm_last_ok_at || ""],
      ["下一次检查", (st.next_sources || []).map(x => x.title + "（" + x.next_in_seconds + "秒后）").join("；")],
    ];
    for (const [k, v] of rows) {
      box.appendChild(mk("div", "k", k));
      box.appendChild(mk("div", "", v));
    }
  }

  function renderSources(sources) {
    const tbody = $("#sourcesTable");
    if (!tbody) return;
    tbody.innerHTML = "";
    for (const s of sources) {
      const tr = document.createElement("tr");
      tr.appendChild(mk("td", "", s.title || s.name));
      tr.appendChild(mk("td", "", s.enabled ? "是" : "否"));
      tr.appendChild(mk("td", "", fmtTime(s.last_run) || "—"));
      tr.appendChild(mk("td", "", fmtTime(s.last_ok) || "—"));
      tr.appendChild(mk("td", "", (s.last_items || 0) + " / " + (s.last_new || 0)));
      tr.appendChild(mk("td", "", (s.latency_ms || 0) + " ms"));
      tr.appendChild(mk("td", "err", s.last_error || ""));
      tbody.appendChild(tr);
    }
  }

  async function refreshNotifications() {
    try {
      const data = await api("/api/notifications?limit=60");
      const tbody = $("#notifTable");
      tbody.innerHTML = "";
      const list = (data.notifications || []).slice().reverse();
      for (const n of list) {
        const tr = document.createElement("tr");
        tr.appendChild(mk("td", "", fmtTime(n.created_at)));
        tr.appendChild(mk("td", "", n.channel));
        tr.appendChild(mk("td", "", n.ok ? "成功" : "失败"));
        tr.appendChild(mk("td", "", n.title || ""));
        tr.appendChild(mk("td", "err", n.error || ""));
        tbody.appendChild(tr);
      }
    } catch (e) { /* ignore */ }
  }

  async function refreshRuns() {
    try {
      const data = await api("/api/runs");
      const tbody = $("#runsTable");
      tbody.innerHTML = "";
      const rows = (data.runs || []).slice().reverse();
      for (const r of rows) {
        const tr = document.createElement("tr");
        tr.appendChild(mk("td", "", fmtTime(r.started_at)));
        tr.appendChild(mk("td", "", fmtTime(r.finished_at)));
        tr.appendChild(mk("td", "", r.items_new));
        tr.appendChild(mk("td", "", r.alerts_new));
        tr.appendChild(mk("td", "", r.llm_ok ? "成功" : "—"));
        tr.appendChild(mk("td", "", r.note || ""));
        tbody.appendChild(tr);
      }
    } catch (e) { /* ignore */ }
  }

  /* ---------------- Tab 与事件绑定 ---------------- */
  function switchTab(name) {
    $$("#tabs button").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
    for (const sec of ["alerts", "calendar", "settings", "system"]) {
      $("#tab-" + sec).classList.toggle("hidden", sec !== name);
    }
    if (name === "alerts") refreshAlerts();
    if (name === "calendar") refreshEvents();
    if (name === "settings") loadConfig();
    if (name === "system") { refreshState(); refreshNotifications(); refreshRuns(); }
  }

  $("#tabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-tab]");
    if (btn) switchTab(btn.dataset.tab);
  });

  $("#alertFilters").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-filter]");
    if (!btn) return;
    $$("#alertFilters button").forEach(b => b.classList.toggle("active", b === btn));
    currentFilter = btn.dataset.filter;
    refreshAlerts();
  });

  $("#btnRunNow").addEventListener("click", async () => {
    const btn = $("#btnRunNow");
    btn.disabled = true;
    try {
      const data = await api("/api/run_now", { method: "POST", body: {} });
      toast(data.message);
    } catch (e) { toast(e.message, true); }
    setTimeout(() => { btn.disabled = false; refreshState(); refreshAlerts(); }, 4000);
  });

  $("#btnReadAll").addEventListener("click", async () => {
    try {
      await api("/api/alerts/read_all", { method: "POST", body: {} });
      await refreshAlerts();
      await refreshState();
      toast("已全部标为已读");
    } catch (e) { toast(e.message, true); }
  });

  /* ---------------- 启动 ---------------- */
  refreshState();
  refreshAlerts();
  setInterval(refreshState, 8000);
  setInterval(() => {
    if (!$("#tab-alerts").classList.contains("hidden")) refreshAlerts();
    if (!$("#tab-calendar").classList.contains("hidden")) refreshEvents();
  }, 15000);
})();
