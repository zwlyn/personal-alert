# -*- coding: utf-8 -*-
"""信息源采集：气象预警/预报、软考、教师招聘、疾控健康提示、本地政府公告、搜索线索。"""
import hashlib
import html as html_mod
import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

from . import http_client as http, rules, policy


class SourceError(Exception):
    pass


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def make_id(source, key):
    return hashlib.sha1(("%s|%s" % (source, key)).encode("utf-8")).hexdigest()[:20]


def clean_text(s, limit=None):
    if not s:
        return ""
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_mod.unescape(s)
    s = re.sub(r"[\u3000\xa0]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[:limit]
    return s


def clean_url(url):
    try:
        u = urlparse(url.strip())
        q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=False)
             if not k.lower().startswith("utm_") and k.lower() not in ("spm", "from", "fr")]
        return urlunparse((u.scheme, u.netloc, u.path, "", urlencode(q), ""))
    except Exception:
        return url.strip()


_A_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_TITLE_RE = re.compile(r"""title\s*=\s*["']([^"']*)["']""", re.I)


def extract_links(html_text, base_url):
    """提取页面链接，返回 [{'text','title','href'(绝对地址)}]。"""
    out = []
    for m in _A_RE.finditer(html_text or ""):
        attrs = m.group(1) or ""
        hm = _HREF_RE.search(attrs)
        if not hm:
            continue
        href = html_mod.unescape(hm.group(1).strip())
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        tm = _TITLE_RE.search(attrs)
        title_attr = clean_text(tm.group(1)) if tm else ""
        text = clean_text(m.group(2))
        if not text and not title_attr:
            continue
        try:
            abs_href = urljoin(base_url, href)
        except Exception:
            continue
        if not abs_href.startswith(("http://", "https://")):
            continue
        out.append({"text": text, "title": title_attr, "href": abs_href})
    return out


def _num(v):
    try:
        f = float(v)
    except Exception:
        return None
    if abs(f) >= 999:  # 中央气象台用 9999 表示缺测，不能当成 9999℃
        return None
    return f


def _fmt_t(v):
    if v is None:
        return "?"
    return ("%d" % v) if abs(v - round(v)) < 1e-6 else ("%.1f" % v)


def _temp_text(low, high):
    if low is not None and high is not None:
        return "%s~%s℃" % (_fmt_t(low), _fmt_t(high))
    if high is not None:
        return "%s℃" % _fmt_t(high)
    if low is not None:
        return "%s℃" % _fmt_t(low)
    return ""


def _clean_weather(s):
    """过滤中央气象台的 9999 / 99999999 缺测占位符。"""
    s = str(s or "").strip()
    if not s or "9999" in s or s.isdigit():
        return ""
    return s


def _weather_info(d):
    a, b = d.get("day_info") or "", d.get("night_info") or ""
    if a and b:
        return a if a == b else "%s转%s" % (a, b)
    return a or b or "天气未知"


def _max_age_days(cfg):
    try:
        return max(1, min(365, int(((cfg or {}).get("filters") or {}).get("max_age_days", 30))))
    except Exception:
        return 30


def _parse_date_any(s):
    """从字符串中解析第一个 YYYY-MM-DD / YYYY/M/D / YYYY年M月D日 日期。"""
    if not s:
        return None
    m = re.search(r"(20\d{2})[-/\.年](\d{1,2})[-/\.月](\d{1,2})", str(s))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except Exception:
        return None


def _is_too_old(d, max_age_days):
    if not d:
        return False
    try:
        return (date.today() - d).days > int(max_age_days)
    except Exception:
        return False


def parse_dt(s):
    s = (s or "").strip()
    for fmt in ("%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 2].strip(), fmt)
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 1. 中央气象台 德清天气预报（站号 FVPPn）
# ---------------------------------------------------------------------------
NMC_WEATHER_URL = "https://www.nmc.cn/rest/weather?stationid=FVPPn"
NMC_FORECAST_PAGE = "https://www.nmc.cn/publish/forecast/AZJ/deqing.html"

_WEATHER_CATS = (rules.CAT_WEATHER, rules.CAT_FORECAST)


def _weather_item(source, key, title, summary, level, reason, url=NMC_FORECAST_PAGE, extra=None):
    return {
        "id": make_id(source, key),
        "source": source,
        "category": rules.CAT_FORECAST,
        "title": title,
        "url": url,
        "summary": summary,
        "published": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rule_level": int(level),
        "rule_reason": reason,
        "payload": extra or {},
    }


def fetch_nmc_weather(cfg, db):
    resp = http.fetch(
        NMC_WEATHER_URL, timeout=20, retries=1,
        headers={"Accept": "application/json, text/javascript, */*; q=0.01", "Referer": NMC_FORECAST_PAGE},
    )
    if not resp.ok:
        raise SourceError("中央气象台天气接口失败：%s" % (resp.error or resp.status))
    data = resp.json()
    if not isinstance(data, dict) or not data.get("data"):
        raise SourceError("中央气象台天气接口返回空数据")
    pred = data["data"].get("predict") or {}
    detail = pred.get("detail") or []
    if not detail:
        raise SourceError("天气预报明细为空")
    days = []
    for d in detail:
        day = d.get("day") or {}
        night = d.get("night") or {}
        wd = day.get("weather") or {}
        wn = night.get("weather") or {}
        wind_d = day.get("wind") or {}
        wind_n = night.get("wind") or {}
        rec = {
            "date": d.get("date") or "",
            "day_info": _clean_weather(wd.get("info")),
            "night_info": _clean_weather(wn.get("info")),
            "high": _num(wd.get("temperature")),
            "low": _num(wn.get("temperature")),
            "precip": _num(d.get("precipitation")) or 0.0,
            "day_wind": _clean_weather("%s%s" % (wind_d.get("direct", ""), wind_d.get("power", ""))),
            "night_wind": _clean_weather("%s%s" % (wind_n.get("direct", ""), wind_n.get("power", ""))),
        }
        score, reason = rules.weather_day_score(rec)
        rec["score"], rec["reason"] = score, reason
        days.append(rec)

    items = []
    today = datetime.now().strftime("%Y-%m-%d")
    # (a) 未来 3 天概览，每天内容变化才产生新条目
    focus = days[:3]
    lines = []
    for d in focus:
        lines.append("%s：%s，%s，%s，降水 %smm" % (
            d["date"][5:], _weather_info(d), _temp_text(d["low"], d["high"]) or "气温未知",
            d["day_wind"] or "微风", _fmt_t(d["precip"])))
    score3 = max(d["score"] for d in focus)
    reasons3 = []
    for d in focus:
        if d["score"] >= 35:
            reasons3.append("%s %s" % (d["date"][5:], d["reason"]))
    reason3 = "；".join(reasons3) if reasons3 else "未来三天天气较平稳"
    brief_title = "德清未来3天天气预报：%s" % ("；".join(
        "%s %s %s" % (d["date"][5:], _weather_info(d), _temp_text(d["low"], d["high"]) or "气温未知") for d in focus))
    key_text = "|".join("%s/%s/%s/%s/%s/%s" % (d["date"], d["day_info"], d["night_info"], d["high"], d["low"], d["precip"]) for d in focus)
    items.append(_weather_item(
        "nmc_weather", "brief-" + key_text, brief_title[:170],
        "中央气象台德清预报（%s 更新）：\n%s\n%s" % (pred.get("publish_time", ""), "\n".join(lines), reason3),
        max(score3, 25), reason3,
    ))
    # (b) 7 天内值得单独提示的天气（≥55 分）
    for d in days:
        if d["score"] < 55:
            continue
        title = "德清天气提醒 %s：%s，%s，降水 %smm，%s" % (
            d["date"][5:], _weather_info(d), _temp_text(d["low"], d["high"]) or "气温未知",
            _fmt_t(d["precip"]), d["day_wind"] or "微风")
        key_text = "%s|%s|%s|%s|%s|%s|%s" % (
            d["date"], d["day_info"], d["night_info"], d["high"], d["low"], d["precip"], d["day_wind"])
        summary = ("日期：%s\n白天：%s %s %s\n夜间：%s %s %s\n降水量：%smm\n触发原因：%s"
                   "\n（数据来源：中央气象台德清预报 %s）" % (
                       d["date"], d["day_info"] or "—",
                       ("%s℃" % _fmt_t(d["high"])) if d["high"] is not None else "—", d["day_wind"] or "",
                       d["night_info"] or "—",
                       ("%s℃" % _fmt_t(d["low"])) if d["low"] is not None else "—", d["night_wind"] or "",
                       _fmt_t(d["precip"]), d["reason"], pred.get("publish_time", "")))
        items.append(_weather_item("nmc_weather", "day-" + key_text, title[:170], summary, d["score"], d["reason"]))
    # 给未来日期的天气条目带上事件日期（便于排序/展示）
    for it in items:
        m = re.search(r"(20\d{2}-\d{2}-\d{2})", it.get("summary", ""))
        if m and m.group(1) >= today:
            it["payload"] = {"event_date": m.group(1)}
    return items


# ---------------------------------------------------------------------------
# 2. 中央气象台 气象灾害预警（全国列表，过滤德清/湖州/浙江省气象台）
# ---------------------------------------------------------------------------
NMC_ALARM_URL = "https://www.nmc.cn/rest/findAlarm?pageNo=1&pageSize=100"
ALARM_REGION_KEYS = ("德清", "湖州", "浙江省气象台", "浙江省气象")


def _extract_alarm_detail(html_text):
    """从预警详情页提取正文（通常只有几百字）。"""
    t = html_text or ""
    # 优先取常见正文容器
    for pat in (r'<div[^>]+class="[^"]*(?:alarm|content|detail|txt)[^"]*"[^>]*>(.*?)</div>',
                r'<article[^>]*>(.*?)</article>'):
        m = re.search(pat, t, re.S | re.I)
        if m:
            txt = clean_text(m.group(1))
            if len(txt) >= 20:
                return txt[:900]
    # 兜底：去掉导航后取最长文本片段
    txt = clean_text(t)
    return txt[:900]


def fetch_nmc_alarm(cfg, db):
    resp = http.fetch(
        NMC_ALARM_URL, timeout=20, retries=1,
        headers={"Accept": "application/json, text/javascript, */*; q=0.01", "Referer": "https://www.nmc.cn/publish/alarm.html"},
    )
    if not resp.ok:
        raise SourceError("气象预警接口失败：%s" % (resp.error or resp.status))
    data = resp.json()
    try:
        lst = data["data"]["page"]["list"]
    except Exception:
        raise SourceError("气象预警接口返回格式异常")
    bootstrapped = bool(db.get_kv("bootstrap_nmc_alarm")) if db else True
    now = datetime.now()
    items = []
    for a in lst:
        title = (a.get("title") or "").strip()
        if not title or "解除" in title:
            continue
        if not any(k in title for k in ALARM_REGION_KEYS):
            continue
        issued = parse_dt(a.get("issuetime") or "")
        # 首次运行只处理最近 24 小时内的预警，避免旧闻推送
        if not bootstrapped and issued and (now - issued) > timedelta(hours=24):
            continue
        if issued and (now - issued) > timedelta(days=7):
            continue
        level, reason = rules.alarm_level(title)
        url = "https://www.nmc.cn" + (a.get("url") or "")
        detail = ""
        if url:
            try:
                r2 = http.fetch(url, timeout=12, retries=0)
                if r2.ok:
                    detail = _extract_alarm_detail(r2.text)
            except Exception:
                detail = ""
        summary = "发布时间：%s\n%s" % (a.get("issuetime") or "", title)
        if detail:
            summary += "\n预警正文：" + detail
        items.append({
            "id": make_id("nmc_alarm", a.get("alertid") or title),
            "source": "nmc_alarm",
            "category": rules.CAT_WEATHER,
            "title": title,
            "url": url,
            "summary": summary[:1500],
            "published": a.get("issuetime") or "",
            "rule_level": level,
            "rule_reason": reason,
            "payload": {"alertid": a.get("alertid"), "issuetime": a.get("issuetime"), "detail": detail[:500]},
        })
    if db and not bootstrapped:
        db.set_kv("bootstrap_nmc_alarm", "1")
    return items


# ---------------------------------------------------------------------------
# 3. Open-Meteo 备用预报（默认关闭）
# ---------------------------------------------------------------------------
def _beaufort_from_kmh(kmh):
    if kmh is None:
        return 0
    try:
        kmh = float(kmh)
    except Exception:
        return 0
    thresholds = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]
    for i, t in enumerate(thresholds):
        if kmh < t:
            return i
    return 12


def fetch_openmeteo(cfg, db):
    url = ("https://api.open-meteo.com/v1/forecast?latitude=30.54&longitude=119.98"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max"
           "&timezone=Asia%2FShanghai&forecast_days=5")
    resp = http.fetch(url, timeout=20, retries=1)
    if not resp.ok:
        raise SourceError("Open-Meteo 请求失败：%s" % (resp.error or resp.status))
    data = resp.json() or {}
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    if not dates:
        raise SourceError("Open-Meteo 返回数据为空")
    items = []
    for i, date in enumerate(dates):
        try:
            high = daily.get("temperature_2m_max", [])[i]
            low = daily.get("temperature_2m_min", [])[i]
            precip = daily.get("precipitation_sum", [])[i] or 0
            wind_kmh = daily.get("wind_speed_10m_max", [])[i]
        except Exception:
            continue
        bf = _beaufort_from_kmh(wind_kmh)
        rec = {
            "date": date, "day_info": "", "night_info": "",
            "high": _num(high), "low": _num(low), "precip": _num(precip) or 0.0,
            "day_wind": ("%d级" % bf) if bf else "", "night_wind": "",
        }
        score, reason = rules.weather_day_score(rec)
        if score < 55:
            continue
        title = "德清天气提醒（Open-Meteo）%s：%s~%s℃，降水 %smm，最大风力 %d 级" % (
            date[5:], _fmt_t(rec["low"]), _fmt_t(rec["high"]), _fmt_t(rec["precip"]), bf)
        key_text = "%s|%s|%s|%s|%s" % (date, high, low, precip, wind_kmh)
        items.append(_weather_item(
            "openmeteo", key_text, title,
            ("%s\n（Open-Meteo 数值预报，作为中央气象台预报的备用交叉验证）" % reason),
            score, reason, url="https://api.open-meteo.com/",
        ))
    return items


# ---------------------------------------------------------------------------
# 4. 软考官网公告 / 考试安排
# ---------------------------------------------------------------------------
RUANKAO_HOME = "https://www.ruankao.org.cn/"
RUANKAO_PLAN = "https://www.ruankao.org.cn/exam/plan.html"
RUANKAO_KW = ("考试", "报名", "准考证", "成绩", "大纲", "通告", "通知", "证书", "合格", "工作安排", "批次", "资格", "机考", "模拟")


def _ruankao_date(url):
    m = re.search(r"/content/(\d{2})(\d{2})(\d{2})", url)
    if m:
        return "20%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return ""


def _fetch_article_text(url, timeout=15, limit=1500):
    try:
        r = http.fetch(url, timeout=timeout, retries=0)
        if not r.ok:
            return ""
        t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S | re.I)
        # 尝试正文容器
        m = re.search(r'<div[^>]+class="[^"]*(?:article|content|TRS_Editor|detail)[^"]*"[^>]*>(.*?)</div>\s*(?:<div|<footer|</body)', t, re.S | re.I)
        body = clean_text(m.group(1)) if m else clean_text(t)
        return body[:limit]
    except Exception:
        return ""


def fetch_ruankao(cfg, db):
    items = []
    errors = []
    pages = [(RUANKAO_HOME, False), (RUANKAO_PLAN, True)]
    now_year = datetime.now().year
    max_age = _max_age_days(cfg)
    for page_url, is_plan in pages:
        resp = http.fetch(page_url, timeout=25, retries=1)
        if not resp.ok:
            errors.append("%s: %s" % (page_url, resp.error or resp.status))
            continue
        links = extract_links(resp.text, page_url)
        for l in links:
            href = l["href"]
            if "/article/content/" not in href and not re.search(r"/article/.+\d{6,}", href):
                continue
            title = clean_text(l["title"] or l["text"])
            if len(title) < 6:
                continue
            # 标题带年份且早于今年 → 往年的考试公告，不再相关
            _ym = re.search(r"(20\d{2})\s*年", title)
            if _ym and int(_ym.group(1)) < datetime.now().year:
                continue
            # 过滤与考生无关的工作会议/调研/出访类新闻
            _meet = ("会议", "培训班", "培训", "调研", "赴", "访问", "交流", "座谈", "召开", "举办",
                     "会见", "考察", "签约", "揭牌", "论坛")
            _keep = ("报名", "准考证", "成绩", "大纲", "考试安排", "工作安排", "通告", "通知", "批次",
                     "合格标准", "单独划定", "模拟练习")
            if any(k in title for k in _meet) and not any(k in title for k in _keep):
                continue
            date = _ruankao_date(href)
            is_annual_plan = bool(re.search(r"20\d{2}\s*年度", title)) and any(
                k in title for k in ("工作安排", "考试工作计划", "考试安排"))
            _my = re.search(r"(20\d{2})\s*年度", title) or re.search(r"(20\d{2})\s*年", title)
            if _my and int(_my.group(1)) < datetime.now().year:
                continue  # 往年考试安排/公告不再保留
            # 时效过滤：只保留最近 max_age_days 天发布的信息（如 2026-11 月之前的软考消息不再保留）
            if date:
                _d = _parse_date_any(date)
                if _is_too_old(_d, max_age):
                    continue
            score, hits, _ = rules.keyword_score(title, default_category=rules.CAT_EXAM)
            level = max(score, 42)
            reason = "软考官网公告"
            # 最新的年度考试工作安排：抓取正文，便于模型提取考试/报名日期
            summary = ("发布日期：%s\n%s\n来源：中国计算机技术职业资格网%s" % (
                date or "未知", title, "（考试安排栏目）" if is_plan else ""))
            if re.search(r"20\d{2}\s*年度", title) and ("工作安排" in title or "考试安排" in title):
                level = max(level, 68)
                reason = "软考年度考试工作安排"
                try:
                    m = re.search(r"(20\d{2})", title)
                    if m and int(m.group(1)) >= now_year - 1:
                        body = _fetch_article_text(href, timeout=15, limit=1800)
                        if body:
                            summary += "\n正文摘要：" + body
                except Exception:
                    pass
            items.append({
                "id": make_id("ruankao", clean_url(href)),
                "source": "ruankao",
                "category": rules.CAT_EXAM,
                "title": title[:200],
                "url": clean_url(href),
                "summary": summary[:2600],
                "published": date,
                "rule_level": min(90, level),
                "rule_reason": reason,
                "payload": {"date": date, "plan_page": is_plan},
            })
    if not items and errors:
        raise SourceError("；".join(errors)[:400])
    return items


# ---------------------------------------------------------------------------
# 5. 软考报名平台（浙江考区报名时间窗口）
# ---------------------------------------------------------------------------
RUANKAO_SIGNUP = "https://bm.ruankao.org.cn/sign/welcome"


def extract_signup_windows(html_text, region="浙江"):
    """从报名平台页面提取某考区的报名时间窗口列表 [(start,end), ...]。"""
    t = html_text or ""
    m = re.search(r'col1[^>]*>\s*%s\s*</div>' % re.escape(region), t)
    if not m:
        return []
    start = m.start()
    end = t.find('<div class="layui-row listCont', m.end())
    block = t[start:end if end > 0 else start + 4000]
    windows = re.findall(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*~\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", block)
    return [(a.strip(), b.strip()) for a, b in windows]


def _parse_ymdhm(s):
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M")
    except Exception:
        return None


def signup_score(windows, now=None):
    """根据报名时间窗口评估重要度，返回 (score, reason, active)。"""
    now = now or datetime.now()
    best = 18
    best_reason = "当前没有进行中的浙江软考报名窗口"
    active = False
    for a, b in windows:
        sdt, edt = _parse_ymdhm(a), _parse_ymdhm(b)
        if not sdt or not edt:
            continue
        if sdt <= now <= edt:
            active = True
            days_left = (edt - now).total_seconds() / 86400.0
            if days_left <= 2:
                return 92, "浙江软考报名窗口进行中，将在 %s 截止（仅剩约 %.1f 天），请立即完成报名缴费" % (b, max(0.0, days_left)), True
            if days_left <= 5:
                return 84, "浙江软考报名窗口进行中，将在 %s 截止（剩余约 %.1f 天）" % (b, days_left), True
            return 76, "浙江软考报名窗口进行中（%s ~ %s），请及时报名缴费" % (a, b), True
        days_to_start = (sdt - now).total_seconds() / 86400.0
        if 0 < days_to_start <= 10:
            sc = 78
            reason = "浙江软考报名将于 %s 开始（%s ~ %s），请提前准备好材料" % (a, a, b)
            if sc > best:
                best, best_reason = sc, reason
        elif 0 < days_to_start <= 30:
            sc = 62
            reason = "浙江软考报名将于 %s 开始（%s ~ %s）" % (a, a, b)
            if sc > best:
                best, best_reason = sc, reason
    return best, best_reason, active


def fetch_ruankao_signup(cfg, db):
    resp = http.fetch(RUANKAO_SIGNUP, timeout=25, retries=1)
    if not resp.ok:
        raise SourceError("软考报名平台抓取失败：%s" % (resp.error or resp.status))
    windows = extract_signup_windows(resp.text, "浙江")
    if not windows:
        raise SourceError("未能从报名平台页面解析到浙江考区时间（页面结构可能已变化）")
    now = datetime.now()
    score, reason, active = signup_score(windows, now)
    win_text = "；".join("%s ~ %s" % (a, b) for a, b in windows)
    title = "软考报名平台（浙江考区）时间窗口：%s" % win_text
    summary = ("全国计算机技术与软件专业技术资格（水平）考试网上报名平台（bm.ruankao.org.cn）显示的浙江考区时间：\n"
               "%s\n当前状态：%s\n说明：报名、缴费均须在规定时间内完成；年度不同时间会更新，本工具会持续监控页面变化。"
               % (win_text, "报名窗口进行中" if active else "当前无进行中的报名窗口"))
    auto_events = []
    for i, (a, b) in enumerate(windows):
        sdt, edt = _parse_ymdhm(a), _parse_ymdhm(b)
        tag = "报名" if i == 0 else "缴费/第二阶段"
        if sdt and sdt.date() >= now.date():
            auto_events.append({
                "title": "软考（浙江）%s开始" % tag,
                "date": sdt.strftime("%Y-%m-%d"), "time": sdt.strftime("%H:%M"),
                "note": "软考报名平台时间窗口：%s ~ %s（请以 bm.ruankao.org.cn 为准）" % (a, b),
                "source": "ruankao_signup",
            })
        if edt and edt.date() >= now.date():
            auto_events.append({
                "title": "软考（浙江）%s截止" % tag,
                "date": edt.strftime("%Y-%m-%d"), "time": edt.strftime("%H:%M"),
                "note": "软考报名/缴费截止：%s（请以 bm.ruankao.org.cn 为准）" % b,
                "source": "ruankao_signup",
            })
    return [{
        "id": make_id("ruankao_signup", "浙江|" + win_text),
        "source": "ruankao_signup",
        "category": rules.CAT_EXAM,
        "title": title[:200],
        "url": RUANKAO_SIGNUP,
        "summary": summary[:1500],
        "published": now.strftime("%Y-%m-%d %H:%M"),
        "rule_level": score,
        "rule_reason": reason,
        "payload": {"windows": windows, "auto_events": auto_events, "active": active},
    }]


# ---------------------------------------------------------------------------
# 6. 政务 CMS（大汉 jcms）接口：德清县政府公告公示、湖州人社事业单位考录
# ---------------------------------------------------------------------------
def _fetch_jcms(base, web_id, tpl_set_id, page_id, tag_id, timeout=20):
    params = {
        "parseType": "bulidstatic", "webId": web_id, "tplSetId": tpl_set_id,
        "pageType": "column", "tagId": tag_id, "editType": "null", "pageId": page_id,
    }
    url = base.rstrip("/") + "/api-gateway/jpaas-publish-server/front/page/build/unit?" + urlencode(params)
    resp = http.fetch(url, timeout=timeout, retries=1, headers={
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": base.rstrip("/") + "/",
    })
    if not resp.ok:
        raise SourceError("政务栏目接口失败：%s" % (resp.error or resp.status))
    data = resp.json()
    if not isinstance(data, dict) or not data.get("success"):
        raise SourceError("政务栏目接口返回异常：%s" % str(data)[:200])
    return ((data.get("data") or {}).get("html") or "")


_A_BLOCK_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)


def _list_entries_with_dates(fragment, base):
    """解析政务 CMS 列表片段，返回 [{'href','text','date'}]；日期取同一 <li> 块里的 YYYY-MM-DD。"""
    entries = []
    blocks = re.findall(r"<li\b[^>]*>(.*?)</li>", fragment or "", re.S | re.I)
    if blocks:
        for block in blocks:
            m = _A_BLOCK_RE.search(block)
            if not m:
                continue
            attrs, inner = m.group(1), m.group(2)
            hm = _HREF_RE.search(attrs)
            if not hm:
                continue
            href = html_mod.unescape(hm.group(1).strip())
            if not href or href.startswith(("javascript:", "#", "mailto:")):
                continue
            tm = _TITLE_RE.search(attrs)
            text = clean_text(tm.group(1)) if tm else clean_text(inner)
            if not text or len(text) < 6:
                text = clean_text(inner) or text
            try:
                abs_href = urljoin(base, href)
            except Exception:
                continue
            entries.append({"href": abs_href, "text": text, "date": _parse_date_any(block)})
        if entries:
            return entries
    return [{"href": l["href"], "text": clean_text(l["title"] or l["text"]),
             "date": _parse_date_any(l["href"])} for l in extract_links(fragment, base)]


# 权威公告源“宽进 + 模型把关”：不再要求命中关键词，只用排除词去掉明显与家庭行动无关的政务/活动类信息
EXCLUDE_COMMON_KW = (
    "会议", "培训", "调研", "考察", "座谈", "论坛", "沙龙", "讲座", "交流", "出访", "走访",
    "慰问", "会见", "签约", "揭牌", "仪式", "举办", "活动", "演出", "展览", "比赛", "赛事",
    "体育", "足球", "篮球", "网球", "奥运", "NBA", "综艺", "电影", "电视剧", "明星", "演唱会",
    "旅游", "景点", "美食", "任免", "职务", "预算", "决算", "收费清单", "收费目录", "涉企收费",
    "采购", "招标", "中标", "成交", "拍卖", "出让", "征地", "普查", "纪念币", "拟聘", "拟选调",
    "拟录用", "公示", "名单", "递补", "入围", "体检", "成绩公布", "工作总结", "述职", "党委",
    "党建", "廉政", "巡视", "巡察", "意识形态", "精神文明",
)


def _jcms_source(source, title_prefix, base, web_id, tpl, page_id, tag_id, include_kw,
                 category, default_level=25, min_score=0, max_age_days=30, exclude_kw=None):
    frag = _fetch_jcms(base, web_id, tpl, page_id, tag_id)
    if not frag.strip():
        raise SourceError("政务栏目接口返回空内容")
    items = []
    seen = set()
    for entry in _list_entries_with_dates(frag, base):
        href = entry["href"]
        text = clean_text(entry["text"])
        pub_date = entry.get("date")
        if not href or len(text) < 6:
            continue
        if href in seen or href.rstrip("/").endswith("/index.html"):
            continue
        if include_kw and not any(k in text for k in include_kw):
            continue
        if exclude_kw and any(k in text for k in exclude_kw):
            continue
        if _is_too_old(pub_date, max_age_days):
            continue  # 只保留最近 N 天的公告
        seen.add(href)
        score, hits, _ = rules.keyword_score(text, default_category=category)
        level = max(default_level, score)
        # 拟聘/体检/考察/递补等公示名单类信息行动价值低（真正的招聘公告/报名类除外）
        _low = ("拟聘", "拟选调", "拟录用", "公示", "名单", "递补", "入围", "体检", "考察", "成绩公布",
                "收费清单", "收费目录", "涉企收费")
        _high = ("招聘公告", "招聘简章", "简章", "招聘工作人员公告", "公开招聘教师", "招聘教师",
                 "报名", "笔试", "面试公告", "资格复审公告")
        if any(k in text for k in _low) and not any(k in text for k in _high):
            level = min(level, 30)
        if score < min_score and level < 55:
            continue
        reason = ("命中关键词：" + "、".join(hits[:5])) if hits else "政务栏目最新公告"
        items.append({
            "id": make_id(source, clean_url(href)),
            "source": source,
            "category": category,
            "title": ("%s：%s" % (title_prefix, text))[:200] if title_prefix else text[:200],
            "url": clean_url(href),
            "summary": text[:500],
            "published": pub_date.isoformat() if pub_date else "",
            "rule_level": min(95, level),
            "rule_reason": reason,
            "payload": {"list_text": text},
        })
    return items


FAMILY_OPPORTUNITY_KW = ("试乘","抢票","预约","亲子","免费开放","体验活动","开放日","市域铁路","地铁","文化馆","博物馆","科技馆","文旅活动","节假日活动","预约参观","免费参观","公益活动")

DEQING_KW = ("招聘", "招考", "选调", "事业", "教师", "考试", "报名", "教育", "学校", "幼儿园",
             "停课", "预警", "应急", "天气", "暴雨", "台风", "寒潮", "高温", "停水", "停电", "停气",
             "燃气", "交通", "管制", "医保", "社保", "医疗", "疫苗", "流感", "疫情", "疾控", "卫生",
             "养老", "儿童", "食品", "中毒", "放假", "调休", "补贴", "公共", "招聘")
HRSS_KW = ("招聘", "招录", "选调", "事业", "教师", "考试", "报名", "公告", "公示", "教育")


def fetch_deqing_gov(cfg, db):
    # 德清县政府公告公示：不再用关键词白名单硬过滤（避免漏掉新词公告），只排除会议/活动/公示名单等无关项，其余交给评分与模型
    items = _jcms_source(
        "deqing_gov", "", "https://www.deqing.gov.cn", "3649",
        "EbfPOAXzHq1Z7NlMsPxSV", "1229212609", "ajax", None, rules.CAT_LOCAL, 22,
        max_age_days=_max_age_days(cfg), exclude_kw=tuple(k for k in EXCLUDE_COMMON_KW if k not in ("活动","展览","演出","举办","旅游","景点","讲座","比赛","赛事","体育","电影","沙龙")) if policy.enabled(cfg) else EXCLUDE_COMMON_KW,
    )
    # 标题命中“教师招聘/英语教师/软考”时改类别
    for it in items:
        score, hits, cat = rules.keyword_score(it["title"] + " " + it["summary"])
        if cat in (rules.CAT_JOB, rules.CAT_HEALTH, rules.CAT_EXAM, rules.CAT_WEATHER) and score >= 45:
            it["category"] = cat
            it["rule_level"] = max(it["rule_level"], score)
    return items


def fetch_huzhou_hrss(cfg, db):
    # 湖州人社事业单位考录：宽进（排除公示/名单等）+ 模型判断
    items = _jcms_source(
        "huzhou_hrss", "湖州市人社局", "http://hrss.huzhou.gov.cn", "3642",
        "FxpejMrST50ExpGclExCW", "1229865914", "list", None, rules.CAT_LOCAL, 20,
        max_age_days=_max_age_days(cfg), exclude_kw=EXCLUDE_COMMON_KW,
    )
    for it in items:
        t = it["title"]
        if any(k in t for k in ("教师", "教育局", "教育系统", "中小学", "幼儿园")):
            it["category"] = rules.CAT_JOB
        _low = ("拟聘", "拟选调", "拟录用", "公示", "名单", "递补", "入围", "体检", "考察", "成绩公布")
        if ("招聘" in t and any(k in t for k in ("公告", "简章")) and not any(k in t for k in _low)):
            it["category"] = rules.CAT_JOB
            it["rule_level"] = max(it["rule_level"], 80 if any(k in t for k in ("教师", "教育局")) else 62)
        if any(k in t for k in ("教师", "英语")):
            _s, _h, _c = rules.keyword_score(t + " " + it["summary"])
            if _c == rules.CAT_JOB and _s >= 60 and not any(k in t for k in _low):
                it["rule_level"] = max(it["rule_level"], min(92, _s))
    return items


# ---------------------------------------------------------------------------
# 7. 中国疾控中心 健康提示
# ---------------------------------------------------------------------------
CNCDC_PAGES = ["https://www.chinacdc.cn/", "https://www.chinacdc.cn/jkts/"]
CNCDC_KW = ("流感", "新冠", "新型冠状", "疫情", "诺如", "手足口", "疫苗", "接种", "麻疹", "水痘",
            "登革热", "猴痘", "呼吸道", "发热", "健康提示", "健康风险", "风险提示", "预警", "中毒",
            "食品", "学校", "儿童", "学生", "老年", "支原体", "合胞病毒", "肺炎", "腹泻", "传染病",
            "防护", "猴痘", "霍乱", "狂犬", "蜱虫", "高温", "中暑", "一氧化碳")


def _date_from_url_or_title(href, text):
    """从疾控文章 URL（tYYYYMMDD_）或标题中的“YYYY年M月”解析发布日期。"""
    m = re.search(r"/t(20\d{2})(\d{2})(\d{2})_", href or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            pass
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", text or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), 1)
        except Exception:
            pass
    return None


def fetch_chinacdc(cfg, db):
    items = []
    errors = []
    today = datetime.now().date()
    max_age = _max_age_days(cfg)
    for page in CNCDC_PAGES:
        resp = http.fetch(page, timeout=20, retries=1)
        if not resp.ok:
            errors.append("%s: %s" % (page, resp.error or resp.status))
            continue
        all_ok = page.rstrip("/").endswith("/jkts")
        seen_href = set()
        for l in extract_links(resp.text, page):
            href = l["href"]
            text = clean_text(l["title"] or l["text"])
            if len(text) < 6 or "chinacdc" not in href:
                continue
            if not re.search(r"\.(?:html?|shtml)$", href):
                continue
            if href in seen_href:
                continue
            # 只保留最近 max_age_days 天内的健康提示/疫情信息
            pub_date = _date_from_url_or_title(href, text)
            if pub_date and _is_too_old(pub_date, max_age):
                continue
            # 过滤工作会议、培训、出访调研类新闻；保留健康提示/疫情/病例/疫苗类
            _meet = ("会议", "培训班", "培训", "调研", "赴", "访问", "交流", "召开", "举办", "座谈",
                     "率团", "会见", "出席", "签约", "揭牌", "论坛")
            _keep = ("健康提示", "健康风险", "风险提示", "提醒", "预警", "病例", "疫情", "暴发", "疫苗")
            if any(k in text for k in _meet) and not any(k in text for k in _keep):
                continue
            if all_ok:
                # 健康提示列表页的部分导航/栏目链接排除
                if any(k in href for k in ("/jkts/index", "/jkyj/", "/jksj/", "/jgxx/")):
                    continue
                if len(text) < 8:
                    continue
            seen_href.add(href)
            score, hits, _ = rules.keyword_score(text, default_category=rules.CAT_HEALTH)
            level = max(score, 38 if all_ok else 26)
            items.append({
                "id": make_id("chinacdc", clean_url(href)),
                "source": "chinacdc",
                "category": rules.CAT_HEALTH,
                "title": text[:200],
                "url": clean_url(href),
                "summary": ("中国疾控中心%s：%s" % ("健康提示" if all_ok else "官网", text)),
                "published": pub_date.isoformat() if pub_date else "",
                "rule_level": min(95, level),
                "rule_reason": ("命中关键词：" + "、".join(hits[:5])) if hits else "中国疾控中心健康提示",
                "payload": {},
            })
    if not items and errors:
        raise SourceError("；".join(errors)[:400])
    return items


# ---------------------------------------------------------------------------
# 8. 湖州市政府门户、德清新闻网（本地）
# ---------------------------------------------------------------------------
LOCAL_KW = ("预约参观", "免费参观", "公益活动", "试乘", "抢票", "预约", "亲子", "免费开放", "体验活动", "开放日", "市域铁路", "地铁", "文化馆", "博物馆", "科技馆", "文旅活动", "节假日活动", "招聘", "选聘", "选调", "招考", "招录", "事业单位", "教师", "教招", "考试", "报名",
            "准考证", "成绩", "证书", "普通话", "教师资格", "软考", "预警", "应急", "天气", "暴雨",
            "强对流", "雷雨", "大风", "台风", "寒潮", "降温", "降雪", "结冰", "积雪", "霜冻", "积水",
            "内涝", "停水", "停电", "停气", "燃气", "抢修", "供水", "供电", "供气", "管网", "降压",
            "封道", "封路", "塌方", "滑坡", "交通", "管制", "道路", "施工", "封闭", "公交", "线路",
            "通知", "公告", "通告", "提醒", "便民", "疫情", "流感", "甲流", "疾控", "疫苗", "接种",
            "预防接种", "传染病", "支原体", "发热", "门诊", "停诊", "医院", "医保", "社保", "养老",
            "教育", "学校", "幼儿园", "开学", "放假", "调课", "延迟开学", "健康", "食品安全",
            "补贴", "消费券", "申领", "儿童", "老人", "安全", "应急")


def _fetch_article_date(url):
    """对列表页没有日期的条目，抓取详情页提取发布日期（取不到则返回 None）。"""
    try:
        r = http.fetch(url, timeout=8, retries=0)
        if not r.ok:
            return None
        t = r.text or ""
        pats = [
            r'<meta[^>]+(?:name|property)=["\'](?:PubDate|publishdate|publish_date|article:published_time|og:release_date|pubdate)["\'][^>]+content=["\']([^"\']+)',
            r'content=["\']([^"\']+)["\'][^>]+(?:name|property)=["\'](?:PubDate|publishdate|publish_date|article:published_time|og:release_date|pubdate)["\']',
            r'(?:发布时间|发布日期|成文日期|发文日期|信息时间)[：:\s]*((?:20\d{2})[-/年.][^\s<]{4,12})',
        ]
        for pat in pats:
            m = re.search(pat, t, re.I)
            if m:
                d = _parse_date_any(m.group(1))
                if d:
                    return d
        return None
    except Exception:
        return None


def _generic_local_source(source, page_url, include_kw, default_level=22, href_filter=None,
                          max_age_days=30, fetch_detail_date=False, exclude_kw=None, detail_budget=12):
    resp = http.fetch(page_url, timeout=20, retries=1)
    if not resp.ok:
        raise SourceError("页面抓取失败：%s" % (resp.error or resp.status))
    items = []
    budget = int(detail_budget)  # 单轮最多抓取多少个详情页来确定发布日期
    for l in extract_links(resp.text, page_url):
        href = l["href"]
        text = clean_text(l["title"] or l["text"])
        if len(text) < 6:
            continue
        if href_filter and not href_filter(href):
            continue
        if include_kw and not any(k in text for k in include_kw):
            continue
        # Local family experiences may contain broad exclusion words.
        if exclude_kw and any(k in text for k in exclude_kw):
            if source not in ("huzhou_gov","dqnews") or not any(k in text for k in FAMILY_OPPORTUNITY_KW):
                continue
        pub_date = _parse_date_any(href) or _parse_date_any(text)
        if pub_date is None and fetch_detail_date and budget > 0:
            budget -= 1
            pub_date = _fetch_article_date(href)
        if _is_too_old(pub_date, max_age_days):
            continue
        score, hits, cat = rules.keyword_score(text)
        level = max(default_level, score)
        if level < 22:
            continue
        items.append({
            "id": make_id(source, clean_url(href)),
            "source": source,
            "category": cat if score >= 30 else rules.CAT_LOCAL,
            "title": text[:200],
            "url": clean_url(href),
            "summary": text[:500],
            "published": pub_date.isoformat() if pub_date else "",
            "rule_level": min(95, level),
            "rule_reason": ("命中关键词：" + "、".join(hits[:5])) if hits else "本地信息",
            "payload": {},
        })
    return items


def fetch_huzhou_gov(cfg, db):
    return _generic_local_source(
        "huzhou_gov", "https://www.huzhou.gov.cn/", LOCAL_KW,
        href_filter=lambda h: "huzhou.gov.cn" in h and not h.rstrip("/").endswith(".gov.cn"),
        max_age_days=_max_age_days(cfg), fetch_detail_date=True, exclude_kw=EXCLUDE_COMMON_KW,
    )


def fetch_dqnews(cfg, db):
    return _generic_local_source(
        "dqnews", "http://www.dqnews.com.cn/", LOCAL_KW,
        href_filter=lambda h: "/dqnews/system/" in h or h.endswith(".shtml"),
        max_age_days=_max_age_days(cfg), exclude_kw=EXCLUDE_COMMON_KW,
    )


# 湖州人才网（招聘公告，含事业单位/教师/医院等；过滤企业招聘，保留编制/事业单位/学校/医院类）
HZHR_KW = ("招聘", "选聘", "选调", "招录", "招考", "事业单位", "教师", "教育", "学校", "医院",
           "卫生", "护士", "编制", "国企", "国有", "公告")
HZHR_EXCLUDE = ("有限公司", "有限责任公司", "公司招聘", "企业招聘", "招聘会", "驾驶员", "厨师",
                "保安", "保洁", "服务员", "销售", "业务员", "客服", "普工")


def fetch_hzhr(cfg, db):
    return _generic_local_source(
        "hzhr", "https://www.hzhr.com/", HZHR_KW, default_level=22,
        href_filter=lambda h: "/news/newsDetail.html" in h,
        max_age_days=_max_age_days(cfg), fetch_detail_date=True,
        exclude_kw=EXCLUDE_COMMON_KW + HZHR_EXCLUDE, detail_budget=20,
    )


# 湖州市卫生健康委员会（疫苗/流感/门诊停诊/医院/健康通知等）
WJW_HZ_KW = ("疫苗", "接种", "流感", "疫情", "传染病", "发热", "门诊", "停诊", "儿科", "医院",
             "医疗", "健康", "筛查", "义诊", "体检", "医保", "托育", "儿童", "老年", "考试",
             "招聘", "公开招聘", "护士", "卫生专业技术资格", "支原体", "看病", "就医")


def fetch_wjw_hz(cfg, db):
    return _generic_local_source(
        "wjw_hz", "http://wjw.huzhou.gov.cn/", WJW_HZ_KW, default_level=22,
        href_filter=lambda h: "wjw.huzhou.gov.cn" in h and "/art/" in h,
        max_age_days=_max_age_days(cfg), fetch_detail_date=True,
        exclude_kw=EXCLUDE_COMMON_KW, detail_budget=20,
    )


# ---------------------------------------------------------------------------
# 9. Bing 网页搜索 RSS（按配置关键词轮换，作为线索兜底）
# ---------------------------------------------------------------------------
BING_URL = "https://www.bing.com/search"
EXCLUDE_HOSTS = (
    "baike.baidu.com", "baike.so.com", "zhidao.baidu.com", "ditu.gaode.com",
    "chinacalendar.app", "zhihu.com", "thepaper.cn", "toutiao.com", "sohu.com",
)
_JOB_REGION_OK = ("浙江", "湖州", "德清", "杭州", "嘉兴", "苏州", "上海", "安吉", "长兴", "南浔")
_JOB_REGION_BAD = ("四川", "成都", "广东", "山东", "河南", "河北", "山西", "陕西", "云南", "贵州",
                   "广西", "福建", "江西", "湖南", "湖北", "安徽", "辽宁", "吉林", "黑龙江", "甘肃",
                   "宁夏", "青海", "新疆", "西藏", "内蒙古", "海南", "重庆", "天津", "北京")
# 搜索线索必须是“具体公告/事件”，纯官网首页、院校、地图、汇总页一律不要
_BING_STRONG_KW = (
    "试乘", "抢票", "预约", "亲子活动", "免费开放", "体验活动", "开放日", "市域铁路", "文旅活动", "节假日活动",
    "公告", "通知", "招聘", "岗位", "简章", "报名", "报名时间", "准考证", "成绩", "考试时间",
    "考试安排", "考试计划", "工作安排", "预警", "停水", "停电", "停气", "封道", "封路", "施工",
    "交通管制", "疫苗", "接种", "停诊", "门诊", "停课", "开学", "放假", "调课", "医保", "缴费",
    "补贴", "消费券", "流感", "疫情", "诺如", "手足口", "寒潮", "暴雨", "台风", "高温", "暴雪", "大风",
    "羽毛球", "羽毛球赛", "羽毛球比赛", "羽毛球联赛", "球馆", "约球", "俱乐部",
    # 个人/手机/账号安全类具体公告
    "漏洞", "补丁", "安全更新", "泄露", "诈骗", "反诈", "木马", "病毒", "恶意软件", "下架", "通报",
    "召回", "盗刷", "冒充", "钓鱼", "越权", "窃取",
)
_BING_JUNK_TITLE = ("官网", "网站", "首页", "百科", "大全", "汇总", "地图")


def _bing_keep(title, desc):
    text = (title or "") + " " + (desc or "")
    if not any(k in text for k in _BING_STRONG_KW):
        return False
    if any(k in (title or "") for k in _BING_JUNK_TITLE) and not any(
            k in (title or "") for k in ("招聘", "公告", "通知", "报名", "预警")):
        return False
    return True


def _bing_rss(query, timeout=15):
    url = http.qs_join(BING_URL, {"q": query, "format": "rss", "count": 15})
    resp = http.fetch(url, timeout=timeout, retries=0)
    if not resp.ok:
        raise SourceError("Bing 搜索失败：%s" % (resp.error or resp.status))
    try:
        root = ET.fromstring(resp.text.strip())
    except Exception as e:
        raise SourceError("Bing RSS 解析失败：%s" % e)
    out = []
    for it in root.findall(".//item")[:12]:
        out.append({
            "title": clean_text(it.findtext("title") or ""),
            "link": (it.findtext("link") or "").strip(),
            "desc": clean_text(it.findtext("description") or "")[:300],
            "pub": (it.findtext("pubDate") or "").strip(),
        })
    return out


SO_URL = "https://www.so.com/s"


def _so_search(query, timeout=15):
    """360 网页搜索结果（Bing RSS 只回通用结果时作为补充）。"""
    url = http.qs_join(SO_URL, {"q": query})
    resp = http.fetch(url, timeout=timeout, retries=0)
    if not resp.ok:
        raise SourceError("360 搜索失败：%s" % (resp.error or resp.status))
    html = resp.text or ""
    out = []
    for blk in re.split(r'<h3[^>]*class="[^"]*\bres-title\b[^"]*"[^>]*>', html)[1:]:
        end = blk.find("</h3>")
        head = blk[:end] if end > 0 else blk[:800]
        m = re.search(r"<a[^>]*>", head)
        if not m:
            continue
        tag = m.group(0)
        md = re.search(r'data-mdurl="([^"]+)"', tag)
        hr = re.search(r'href="([^"]+)"', tag)
        link = html_mod.unescape((md or hr).group(1)) if (md or hr) else ""
        if link.startswith("/"):
            link = "https://www.so.com" + link
        try:
            lhost = urlparse(link).netloc.lower()
        except Exception:
            continue
        # 不要 360 自家 AI 摘要页/问答页和在线问卷（不是可核验的新闻原文）
        if lhost == "so.com" or lhost.endswith(".so.com") or lhost in (
                "wjx.cn", "www.wjx.cn", "wenjuan.com", "www.wenjuan.com", "jinshuju.net"):
            continue
        title = clean_text(head[m.end():end if end > 0 else len(head)])
        rest = clean_text(blk[end + 5:end + 5 + 2500]) if end > 0 else ""
        pub = ""
        dm = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", rest)
        if not dm:
            dm = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", rest)
        if dm:
            try:
                pub = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))).isoformat()
            except ValueError:
                pub = ""
        if not title or not link.startswith("http"):
            continue
        out.append({"title": title[:200], "link": link, "desc": rest[:300], "pub": pub})
    return out[:12]


def _web_search(query, timeout=15):
    """Bing RSS + 360 网页搜索合并去重；全部失败才抛错。"""
    out, errors = [], 0
    for fn in (_bing_rss, _so_search):
        try:
            out.extend(fn(query, timeout=timeout))
        except Exception:
            errors += 1
    if not out and errors:
        raise SourceError("网络搜索无可用结果")
    seen, uniq = set(), []
    for r in out:
        key = clean_url(r.get("link") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        uniq.append(r)
    return uniq


def fetch_bing_search(cfg, db):
    queries = list(cfg.get("search_queries") or [])
    if policy.enabled(cfg):
        extra = (cfg.get("policy") or {}).get("family_opportunity_queries") or []
        queries = list(dict.fromkeys(queries + [q for q in extra if isinstance(q,str) and q.strip()]))
    per = int((cfg.get("schedule") or {}).get("search_queries_per_loop", 4))
    if db:
        try:
            cursor = int(db.get_kv("bing_cursor", "0"))
        except Exception:
            cursor = 0
    else:
        cursor = 0
    chosen = [queries[(cursor + i) % len(queries)] for i in range(min(per, len(queries)))]
    if db and queries:
        db.set_kv("bing_cursor", (cursor + len(chosen)) % len(queries))
    items = []
    errors = 0
    for q in chosen:
        try:
            results = _web_search(q)
        except Exception:
            errors += 1
            continue
        max_age = _max_age_days(cfg)
        for r in results:
            title, link, desc = r["title"], r["link"], r["desc"]
            if not title or not link.startswith("http"):
                continue
            pub = (r.get("pub") or "")[:10]
            try:
                if pub and (date.today() - date.fromisoformat(pub)).days > max_age:
                    continue
            except ValueError:
                pass
            link = clean_url(link)
            try:
                host = urlparse(link).netloc.lower()
            except Exception:
                continue
            if any(host == h or host.endswith("." + h) for h in EXCLUDE_HOSTS):
                continue
            text = title + " " + desc
            ok, score, cat, hits = rules.search_prescreen(text)
            if not ok or score < 26:
                continue
            if not _bing_keep(title, desc):
                continue
            # 带地域关键词的查询，要求结果文本里真的出现本地地名，避免搜到外地无关页面
            region_words = [w for w in ("德清", "湖州", "浙江", "安吉", "长兴", "南浔", "吴兴") if w in q]
            if region_words and not any(w in text for w in region_words):
                # 官方站点（ gov.cn / ruankao.org.cn / edu.cn ）的高分结果仍保留
                official = (host == "gov.cn" or host.endswith(".gov.cn") or host.endswith("ruankao.org.cn")
                            or host.endswith(".edu.cn"))
                if not (official and score >= 40):
                    continue
            # 外省招聘/天气类结果过滤（避免只搜到外地信息）
            if cat == rules.CAT_JOB and any(k in text for k in _JOB_REGION_BAD) and not any(k in text for k in _JOB_REGION_OK):
                continue
            if cat == rules.CAT_WEATHER and any(k in text for k in ("广东", "四川", "山东", "河南", "新疆", "黑龙江", "福建", "广西", "海南")) and not any(k in text for k in _JOB_REGION_OK):
                continue
            items.append({
                "id": make_id("bing_search", link) if policy.enabled(cfg) else (make_id("bing_search", "q=%s|%s" % (q, link)) if "德清" not in q else make_id("bing_search", link)),
                "source": "bing_search",
                "category": cat,
                "title": title[:200],
                "url": link,
                "summary": (desc + "\n（搜索线索：%s）" % q)[:900],
                "published": r["pub"][:40],
                "rule_level": min(90, score),
                "rule_reason": "搜索关键词“%s”命中：%s" % (q, "、".join(hits[:5])),
                "payload": {"query": q},
            })
    if chosen and errors == len(chosen):
        raise SourceError("Bing 搜索本轮全部失败")
    return items


def search_hot_topic(topic, cfg, today=None):
    """Bounded direct search for a public clue; only fresh trusted detail URLs are queued."""
    today = today or date.today()
    headline=clean_text(topic.get("title"), limit=160)
    if not headline:
        return []
    # No LLM-generated URL or query, and no private profile sent to the search provider.
    query=headline + (" 官方 发布" if topic.get("attempts") else "")
    results=list(_bing_rss(query, timeout=10))
    seen=set()
    kind=topic.get("kind")
    ranked=[]
    def grams(t):
        t=re.sub(r"\W+","",str(t).lower())
        return {t[i:i+2] for i in range(len(t)-1)}
    query_grams=grams(headline)
    def consider(r):
        title=clean_text(r.get("title"),limit=200)
        link=clean_url(r.get("link") or "")
        if not title or not policy.trust_url(link) or link in seen:
            return
        # Exclude obvious portals; never infer a publication date from scraping time.
        if urlparse(link).path in ("","/"):
            return
        try:
            pub=parsedate_to_datetime(r.get("pub") or "").date()
        except (ValueError,TypeError,OverflowError,AttributeError):
            pub=_parse_date_any(r.get("pub")) or _parse_date_any(link)
        if not pub or pub>today or pub<today-timedelta(days=7):
            return
        seen.add(link)
        cat="科技与认知" if kind=="knowledge" else rules.keyword_score(title)[2]
        item={"id":make_id("bing_search",link),"source":"hot_verify","category":cat,
                    "title":title,"url":link,"summary":clean_text(r.get("desc"),limit=300),
                    "published":pub.isoformat(),"rule_level":48,"rule_reason":"热点主动核验（非热度）",
                    "payload":{"hot_topic":headline,"hot_topic_id":topic["id"],"hot_kind":kind}}
        overlap=len(query_grams & grams(title+" "+str(r.get("desc") or "")))
        official=policy.trusted_action_url(link) and kind in ("risk","opportunity")
        ranked.append((int(official),overlap,item))
    for r in results:
        consider(r)
    if not ranked:
        # Bing RSS 没给出可信原文时，用 360 搜索兜底（同样只接受可信域名、7 天内、非门户页）
        try:
            for r in _so_search(query, timeout=10):
                consider(r)
        except Exception:
            pass
    ranked.sort(key=lambda x:(x[0],x[1]),reverse=True)
    return [x[2] for x in ranked[:2]]


# ---------------------------------------------------------------------------
# 10. 大众网站热点：微博热搜 + 百度/头条/抖音热榜（严格关键词过滤，再交给模型复核）
# 说明：小红书网页搜索需要登录 Cookie 与请求签名，没有公开接口，无法在本工具内直接抓取；
#      这里用微博热搜与主流大众热榜覆盖大众网站上的突发/民生/健康/招聘线索。
# ---------------------------------------------------------------------------
HOT_REGION_WORDS = ("浙江", "湖州", "德清", "安吉", "长兴", "南浔", "莫干山", "杭州", "嘉兴")
HOT_OTHER_REGIONS = ("四川", "成都", "广东", "山东", "河南", "河北", "山西", "陕西", "云南", "贵州",
                     "广西", "福建", "江西", "湖南", "湖北", "安徽", "辽宁", "吉林", "黑龙江", "甘肃",
                     "宁夏", "青海", "新疆", "西藏", "内蒙古", "海南", "重庆", "天津", "北京", "江苏",
                     "上海", "深圳", "广州", "南京", "武汉", "西安", "郑州", "长沙", "沈阳", "哈尔滨")
HOT_TOPIC_WORDS = (
    "暴雨", "大暴雨", "特大暴雨", "台风", "强降雨", "强对流", "雷雨大风", "高温", "寒潮", "暴雪",
    "降雪", "道路结冰", "大风", "冰雹", "洪水", "内涝", "积水", "山洪", "滑坡", "泥石流", "地震",
    "停水", "停电", "停气", "燃气泄漏", "漏气", "爆炸", "火灾", "交通管制", "封道", "封路", "停运",
    "停课", "流感", "甲流", "乙流", "新冠", "疫情", "诺如", "手足口", "水痘", "麻疹", "疫苗",
    "疾控", "食物中毒", "食品安全", "招聘公告", "教师招聘", "公开招聘", "事业单位", "公务员",
    "软考", "准考证", "报名", "考试时间", "医保", "社保", "育儿补贴", "消费券", "预警",
    "寒潮预警", "暴雨预警", "台风预警", "停课通知",
    # 个人/手机/账号/反诈安全
    "诈骗", "反诈", "骗局", "木马", "病毒", "恶意软件", "漏洞", "安全更新", "数据泄露", "个人信息",
    "盗号", "盗刷", "钓鱼", "勒索", "召回", "下架", "违规", "摄像头", "充电宝", "起火",
)
# 娱乐/社会/体育/国外等热搜噪声：即使含“教师/报名/暴雨”等词也直接忽略，避免浪费模型算力
HOT_EXCLUDE_WORDS = (
    "明星", "艺人", "网红", "主播", "直播", "恋情", "婚礼", "离婚", "综艺", "电影", "电视剧",
    "演唱会", "体育", "足球", "篮球", "网球", "NBA", "世界杯", "奥运", "澳网", "资格赛", "游戏",
    "律师", "回应", "热议", "网友", "瓜", "身亡", "去世", "离世", "轻生", "烧炭", "遇难", "遇害",
    "杀人", "判刑", "庭审", "官宣", "辟谣", "揭秘", "盘点", "排行", "八卦", "爆料", "卖玉",
    "脱岗", "空饷", "八卦",
)
HOT_FOREIGN_WORDS = ("美国", "日本", "俄罗斯", "韩国", "朝鲜", "印度", "巴基斯坦", "以色列", "乌克兰",
                     "英国", "法国", "德国", "意大利", "西班牙", "加拿大", "澳大利亚", "巴西", "阿根廷",
                     "巴拉圭", "泰国", "越南", "马来西亚", "新加坡", "印尼", "菲律宾", "缅甸", "柬埔寨",
                     "老挝", "尼泊尔", "斯里兰卡", "伊朗", "伊拉克", "叙利亚", "土耳其", "沙特", "埃及",
                     "南非", "墨西哥", "欧洲", "欧盟", "联合国", "海外", "国外", "全球")


def _hot_keyword_filter(text):
    """大众热榜话题过滤：命中安全/健康/本地/招聘/考试等强关键词才进入分析队列。"""
    t = text or ""
    if any(k in t for k in HOT_EXCLUDE_WORDS):
        return False, 0, [], rules.CAT_OTHER
    if not any(k in t for k in HOT_TOPIC_WORDS):
        return False, 0, [], rules.CAT_OTHER
    score, hits, cat = rules.keyword_score(t)
    region = any(k in t for k in HOT_REGION_WORDS)
    # 纯外省/国外话题（不含浙江/湖州/德清）直接忽略，减少无关热搜
    if not region and any(k in t for k in HOT_FOREIGN_WORDS):
        return False, score, hits, cat
    if not region and any(k in t for k in HOT_OTHER_REGIONS):
        return False, score, hits, cat
    if not region and score < 30:
        return False, score, hits, cat
    return True, score, hits, cat


def _hot_item(source, board, rank, word, hot, url, text_extra="", cfg=None):
    word = clean_text(word)
    if not word:
        return None
    text = word + " " + (text_extra or "")
    # Radar ingests all bounded public headlines. Legacy behavior remains available.
    from . import radar
    if cfg is not None and radar.enabled(cfg):
        if rank > radar.bounded(cfg, "per_board", 1, 100):
            return None
        return {"id":make_id(source,board+"|"+word),"source":source,"title":word,
                "url":clean_url(url) if url else "", "payload":{"board":board,"rank":rank}}
    ok, score, hits, cat = _hot_keyword_filter(text)
    if not ok:
        return None
    region = any(k in text for k in HOT_REGION_WORDS)
    if region:
        score = min(95, score + 6)
    return {
        "id": make_id(source, word.strip("#")),
        "source": source,
        "category": cat if cat else rules.CAT_OTHER,
        "title": ("[%s] %s" % (board, word))[:200],
        "url": clean_url(url) if url else "",
        "summary": ("%s第 %s 位，热度 %s。来自%s（大众网站热点线索，仅作预警参考，"
                    "请以官方发布为准）。%s" % (
                        board, rank, hot if hot not in (None, "") else "未知",
                        "大众热榜" if source == "hot_boards" else "微博热搜",
                        clean_text(text_extra)[:120])).strip(),
        "published": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rule_level": int(min(95, max(score, 25))),
        "rule_reason": "热榜话题命中：" + "、".join(hits[:5]) + ("（含本地地名）" if region else ""),
        "payload": {"board": board, "rank": rank, "hot": hot},
    }


def fetch_weibo_hot(cfg, db):
    resp = http.fetch(
        "https://weibo.com/ajax/side/hotSearch", timeout=15, retries=1,
        headers={"Referer": "https://weibo.com/", "Accept": "application/json, text/plain, */*"},
    )
    if not resp.ok:
        raise SourceError("微博热搜抓取失败：%s" % (resp.error or resp.status))
    j = resp.json()
    if not isinstance(j, dict):
        raise SourceError("微博热搜返回格式异常")
    realtime = ((j.get("data") or {}).get("realtime")) or []
    items = []
    seen = set()
    for idx, x in enumerate(realtime, 1):
        if not isinstance(x, dict):
            continue
        word = clean_text(x.get("word") or x.get("note") or "")
        if not word or word in seen:
            continue
        seen.add(word)
        extra = clean_text(x.get("note") or "") + " " + clean_text(x.get("category") or "")
        url = "https://s.weibo.com/weibo?q=" + quote("#" + word.strip("#") + "#")
        it = _hot_item("weibo_hot", "微博热搜", idx, word, x.get("num"), url, extra, cfg)
        if it:
            items.append(it)
    return items


def fetch_hot_boards(cfg, db):
    items = []
    errors = []
    ok_count = 0
    # --- 百度热搜 ---
    try:
        r = http.fetch("https://top.baidu.com/api/board?platform=wise&tab=realtime", timeout=15, retries=0)
        j = r.json() if r.ok else None
        if isinstance(j, dict):
            ok_count += 1
            rank = 0
            seen = set()
            for card in ((j.get("data") or {}).get("cards") or []):
                for group in (card.get("content") or []):
                    for it in (group.get("content") or []):
                        if not isinstance(it, dict):
                            continue
                        word = clean_text(it.get("word") or it.get("query") or "")
                        if not word or word in seen:
                            continue
                        seen.add(word)
                        rank += 1
                        url = it.get("url") or ("https://www.baidu.com/s?wd=" + quote(word))
                        x = _hot_item("hot_boards", "百度热搜", rank, word,
                                      it.get("hotScore") or it.get("hotChange"), url,
                                      clean_text(it.get("desc") or ""), cfg)
                        if x:
                            items.append(x)
        else:
            errors.append("百度热搜：%s" % (r.error or r.status))
    except Exception as e:
        errors.append("百度热搜：%r" % (e,))
    # --- 头条热榜 ---
    try:
        r = http.fetch("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", timeout=15, retries=0)
        j = r.json() if r.ok else None
        if isinstance(j, dict) and isinstance(j.get("data"), list):
            ok_count += 1
            for rank, d in enumerate(j["data"], 1):
                if not isinstance(d, dict):
                    continue
                word = clean_text(d.get("Title") or "")
                if not word:
                    continue
                cid = d.get("ClusterId")
                url = ("https://www.toutiao.com/trending/%s/" % cid) if cid else clean_url(d.get("Url") or "")
                x = _hot_item("hot_boards", "头条热榜", rank, word, d.get("HotValue"), url, cfg=cfg)
                if x:
                    items.append(x)
        else:
            errors.append("头条热榜：%s" % (r.error or r.status))
    except Exception as e:
        errors.append("头条热榜：%r" % (e,))
    # --- 抖音热榜 ---
    try:
        r = http.fetch("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", timeout=15, retries=0)
        j = r.json() if r.ok else None
        if isinstance(j, dict) and isinstance(j.get("word_list"), list):
            ok_count += 1
            for rank, d in enumerate(j["word_list"], 1):
                if not isinstance(d, dict):
                    continue
                word = clean_text(d.get("word") or "")
                if not word:
                    continue
                url = "https://www.douyin.com/search/" + quote(word)
                x = _hot_item("hot_boards", "抖音热榜", rank, word, d.get("hot_value"), url, cfg=cfg)
                if x:
                    items.append(x)
        else:
            errors.append("抖音热榜：%s" % (r.error or r.status))
    except Exception as e:
        errors.append("抖音热榜：%r" % (e,))
    if ok_count == 0:
        raise SourceError("；".join(errors)[:400] or "大众热榜全部抓取失败")
    return items


# ---------------------------------------------------------------------------
# 源注册表
# ---------------------------------------------------------------------------
# 全国 / 国际新闻与政策 RSS 源
# ---------------------------------------------------------------------------
def _rss_items(url, limit=40, timeout=15):
    resp = http.fetch(url, timeout=timeout, retries=0)
    if not resp.ok:
        raise SourceError("RSS 抓取失败：%s" % (resp.error or resp.status))
    try:
        root = ET.fromstring((resp.text or "").strip())
    except Exception as e:
        raise SourceError("RSS 解析失败：%s" % e)
    out = []
    for it in root.findall(".//item")[:limit]:
        out.append({
            "title": clean_text(it.findtext("title") or ""),
            "link": (it.findtext("link") or "").strip(),
            "desc": clean_text(it.findtext("description") or "")[:400],
            "pub_raw": (it.findtext("pubDate") or "").strip(),
        })
    if not out:
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall(".//a:entry", ns)[:limit]:
            le = entry.find("a:link", ns)
            out.append({
                "title": clean_text(entry.findtext("a:title", "", ns)),
                "link": (le.get("href") if le is not None else "") or "",
                "desc": clean_text(entry.findtext("a:summary", "", ns) or "")[:400],
                "pub_raw": (entry.findtext("a:published", "", ns) or entry.findtext("a:updated", "", ns) or "").strip(),
            })
    return out


def _parse_pub_date(s):
    s = (s or "").strip()
    if not s:
        return ""
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except Exception:
        pass
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""
    return ""


# 安全类 RSS 源（feed.security=True）：整站都是安全内容，改按安全关键词过滤打分
_NEWS_SECURITY_KW = (
    "漏洞", "补丁", "安全更新", "攻击", "入侵", "泄露", "勒索", "木马", "病毒", "恶意", "钓鱼",
    "诈骗", "反诈", "黑产", "隐私", "劫持", "后门", "越权", "CVE", "APT", "密码", "账号",
    "手机", "安卓", "Android", "iOS", "iPhone", "苹果", "鸿蒙", "Windows", "macOS", "Linux",
    "浏览器", "Chrome", "路由器", "摄像头", "固件", "儿童", "智能家居", "充电宝", "数据库",
    "开源", "供应链", "Wi-Fi", "蓝牙", "数据泄露",
)


def fetch_news_rss(cfg, db):
    spec = (cfg.get("sources") or {}).get("news_rss") or {}
    feeds = spec.get("feeds") or []
    keywords = [k for k in (spec.get("keywords") or []) if isinstance(k, str) and k.strip()]
    max_age = _max_age_days(cfg)
    today = date.today()
    items, errors = [], 0
    for feed in feeds:
        if not isinstance(feed, dict) or not feed.get("url"):
            continue
        fname = feed.get("name") or ""
        security_feed = bool(feed.get("security"))
        try:
            rows = _rss_items(feed["url"], limit=int(feed.get("limit") or 40))
        except Exception:
            errors += 1
            continue
        for r in rows:
            title, link, desc = r["title"], r["link"], r["desc"]
            if not title or not link.startswith("http"):
                continue
            pub = _parse_pub_date(r.get("pub_raw"))
            if pub:
                try:
                    if (today - date.fromisoformat(pub)).days > max_age:
                        continue
                except ValueError:
                    pass
            text = title + " " + desc
            low = text.lower()
            if security_feed:
                sec_hits = [k for k in _NEWS_SECURITY_KW if k.lower() in low]
                if not sec_hits:
                    continue
                hits = sec_hits
                score = max(60, min(90, 62 + 8 * min(3, len(sec_hits))))
                cat = rules.keyword_score(text)[2] or "安全"
                # 安全源文章必须留够篇幅给核证（漏洞/诈骗类需要原文依据）
                if len(text.strip()) < 30:
                    continue
            else:
                hits = [k for k in keywords if k.lower() in low]
                ok, score, cat, rhits = rules.search_prescreen(text)
                # 单个关键词命中（53 分）不再送模型，两个及以上（62+）才送，控制 RSS 噪声占用的模型额度
                if hits:
                    score = max(score, min(80, 44 + 9 * min(4, len(hits))))
                if score < 50:
                    continue
                if not ok and not hits:
                    continue
            link = clean_url(link)
            items.append({
                "id": make_id("news_rss", link),
                "source": "news_rss",
                "category": cat if cat else "综合",
                "title": title[:200],
                "url": link,
                "summary": desc[:500],
                "published": pub,
                "rule_level": min(95, int(score)),
                "rule_reason": ("兴趣关键词：%s" % "、".join(hits[:5])) if hits else ("规则命中：%s" % "、".join(rhits[:5])),
                "payload": {"feed": fname},
            })
    if not items and errors and feeds:
        raise SourceError("新闻 RSS 全部抓取失败")
    return items


# ---------------------------------------------------------------------------
SOURCE_FUNCS = {
    "nmc_weather": fetch_nmc_weather,
    "nmc_alarm": fetch_nmc_alarm,
    "openmeteo": fetch_openmeteo,
    "ruankao": fetch_ruankao,
    "ruankao_signup": fetch_ruankao_signup,
    "deqing_gov": fetch_deqing_gov,
    "huzhou_hrss": fetch_huzhou_hrss,
    "huzhou_gov": fetch_huzhou_gov,
    "chinacdc": fetch_chinacdc,
    "dqnews": fetch_dqnews,
    "bing_search": fetch_bing_search,
    "news_rss": fetch_news_rss,
    "weibo_hot": fetch_weibo_hot,
    "hot_boards": fetch_hot_boards,
    "hzhr": fetch_hzhr,
    "wjw_hz": fetch_wjw_hz,
}
