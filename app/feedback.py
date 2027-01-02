# -*- coding: utf-8 -*-
"""邮件回复评价闭环：读取用户对提醒邮件的回复（如“1 有用 2 没用 3 重复”），
把反馈写入数据库，并生成给模型看的筛选偏好摘要。只用 Python 标准库。"""
import email
import hashlib
import imaplib
import json
import logging
import re
import time
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr

log = logging.getLogger("alert.feedback")

_MAX_SEEN = 500

_POS_WORDS = ("有用", "值得", "好", "赞", "👍", "需要", "重要", "及时", "收到", "ok", "OK", "可以")
_NEG_DUP_WORDS = ("重复", "已知", "看过", "看过了", "早就知道", "之前推过")
_NEG_WORDS = ("没用", "无用", "不需要", "不要", "别推", "取消", "不关心", "不感兴趣", "没兴趣",
              "无关", "太泛", "没意义", "无意义", "认知", "垃圾", "👎", "差", "无聊", "广告", "算了")

_KW_PATTERN = "|".join(re.escape(w) for w in sorted(
    set(_POS_WORDS + _NEG_DUP_WORDS + _NEG_WORDS), key=len, reverse=True))
# 行内编号 + 评价，例如：1 有用 / 2. 没用 / 第3条重复 / 1：好 / 1👍
_ITEM_RE = re.compile(
    r"(?:第\s*)?(?<![\d\-/.])(\d{1,2})\s*(?:号|条|项)?\s*[\.、,，:：\-—)\]]?\s*(%s)" % _KW_PATTERN)
_ALL_RE = re.compile(r"(?:全部|全都|所有|都)\s*(?:都)?\s*(%s)" % _KW_PATTERN)

_QUOTE_MARKERS = re.compile(
    r"^(?:"
    r"-{2,}\s*(?:原始邮件|Original Message|邮件原件)\s*-{2,}|"
    r"在\s*.{0,80}\s*写道\s*[:：]?|"
    r"On\s+.{0,120}\s+wrote\s*:|"
    r"(?:发件人|From)\s*[:：]|"
    r"(?:发送时间|Sent)\s*[:：]"
    r")", re.I)


def _decode(value):
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)


def strip_quoted(text):
    """只保留用户新写的内容，去掉历史引用（> 行、原始邮件头等）。"""
    lines = []
    for raw in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if _QUOTE_MARKERS.match(line.strip()):
            break
        if line.lstrip().startswith((">", "＞")):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def classify_word(word):
    w = str(word or "").strip()
    if w in _NEG_DUP_WORDS:
        return -1, "重复"
    if w in _NEG_WORDS:
        return -1, "没用"
    return 1, "有用"


def parse_reply(text, total=None):
    """解析回复里的评价。返回 [(编号(1开始), verdict, label)]；全部评价会展开成各个编号。"""
    body = strip_quoted(text)
    if not body:
        return []
    found = {}
    for m in _ITEM_RE.finditer(body):
        idx = int(m.group(1))
        if idx < 1 or idx > 99:
            continue
        verdict, label = classify_word(m.group(2))
        found[idx] = (verdict, label)
    if total and not found:
        # “全部有用/都没用”之类的整体评价
        am = _ALL_RE.search(body)
        if am:
            verdict, label = classify_word(am.group(1))
            for i in range(1, int(total) + 1):
                found[i] = (verdict, label)
        elif int(total) == 1:
            # 单条提醒邮件：直接回复“有用/没用”也认
            low = body.lower()
            for w in sorted(_NEG_DUP_WORDS, key=len, reverse=True):
                if w in low:
                    found[1] = (-1, "重复")
                    break
            if not found:
                for w in sorted(_NEG_WORDS, key=len, reverse=True):
                    if w in low:
                        found[1] = (-1, "没用")
                        break
            if not found:
                for w in sorted(_POS_WORDS, key=len, reverse=True):
                    if w in low:
                        found[1] = (1, "有用")
                        break
    return [(i, found[i][0], found[i][1]) for i in sorted(found)]


def extract_text(msg):
    """从邮件对象取纯文本正文（没有 text/plain 时把 HTML 去标签）。"""
    plain, html = [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "").lower()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                txt = payload.decode(charset, errors="replace")
            except LookupError:
                txt = payload.decode("utf-8", errors="replace")
        except Exception:
            continue
        if ctype == "text/plain":
            plain.append(txt)
        else:
            html.append(txt)
    if plain:
        return "\n".join(plain)
    if html:
        txt = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", "\n".join(html))
        txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", txt)
        txt = re.sub(r"<[^>]+>", "", txt)
        return txt
    return ""


def _imap_host(em):
    host = str(em.get("imap_host") or "").strip()
    if host:
        return host
    smtp = str(em.get("smtp_host") or "").strip()
    if "qq.com" in smtp:
        return "imap.qq.com"
    if "163.com" in smtp:
        return "imap.163.com"
    if "126.com" in smtp:
        return "imap.126.com"
    if "gmail.com" in smtp:
        return "imap.gmail.com"
    if "outlook" in smtp or "hotmail" in smtp:
        return "imap-mail.outlook.com"
    if "foxmail.com" in smtp:
        return "imap.qq.com"
    # 未知服务商不自动猜测，避免连接不存在的域名拖慢/卡住主循环；需在配置里写 imap_host
    return ""


def _allowed_senders(em):
    out = set()
    for raw in re.split(r"[,;，；]", str(em.get("to") or "")):
        addr = parseaddr(raw.strip())[1].strip().lower()
        if addr:
            out.add(addr)
    user = str(em.get("username") or "").strip().lower()
    if "@" in user:
        out.add(user)
    return out


def _msg_ids(*values):
    out = []
    for v in values:
        for m in re.findall(r"<[^>@\s]+@[^>]+>", str(v or "")):
            if m not in out:
                out.append(m)
    return out


def _seen_ids(db):
    try:
        data = json.loads(db.get_kv("feedback_seen_msgids", "[]") or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _mark_seen(db, key):
    ids = _seen_ids(db)
    if key in ids:
        return
    ids.append(key)
    try:
        db.set_kv("feedback_seen_msgids", json.dumps(ids[-_MAX_SEEN:]))
    except Exception:
        pass


def check_replies(cfg, db, max_messages=30):
    """轮询收件箱未读邮件，解析对已发提醒邮件的评价并落库。返回新增评价条数。"""
    em = ((cfg.get("notify") or {}).get("email") or {})
    if not em.get("enabled") or not em.get("password"):
        return 0
    if em.get("feedback_enabled") is False:
        return 0
    host = _imap_host(em)
    account = str(em.get("username") or "") or str(em.get("to") or "").split(",")[0].strip()
    if not host or not account:
        return 0
    try:
        port = int(em.get("imap_port") or 993)
    except (TypeError, ValueError):
        port = 993
    allowed = _allowed_senders(em)
    seen = set(_seen_ids(db))
    added = 0
    conn = None
    try:
        try:
            conn = imaplib.IMAP4_SSL(host, port, timeout=25)
        except TypeError:
            # 旧版 Python（<3.9）IMAP4_SSL 不接受 timeout 参数
            conn = imaplib.IMAP4_SSL(host, port)
        conn.login(account, em.get("password") or "")
        status, _ = conn.select("INBOX", readonly=False)
        if status != "OK":
            log.warning("邮件评价读取：无法打开收件箱 %s", status)
            return 0
        # 只看最近 7 天、发件人是自己邮箱的未读邮件（用户回复提醒邮件就是自己发给自己），
        # 避免碰用户其他未读私人邮件，也避免首次扫描翻出大量旧邮件
        since = (datetime.now() - timedelta(days=7)).strftime("%d-%b-%Y")
        try:
            status, data = conn.search(None, "UNSEEN", "FROM", '"%s"' % account, "SINCE", since)
        except Exception:
            try:
                status, data = conn.search(None, "UNSEEN", "SINCE", since)
            except Exception:
                status, data = conn.search(None, "UNSEEN")
        if status != "OK" or not data:
            return 0
        nums = (data[0] or b"").split()
        nums = nums[-int(max_messages):]
        for num in nums:
            try:
                st, fetched = conn.fetch(num, "(BODY.PEEK[])")
            except Exception:
                continue
            raw = b""
            if st == "OK" and fetched:
                for chunk in fetched:
                    if isinstance(chunk, tuple) and len(chunk) >= 2:
                        raw = chunk[1]
                        break
                if not raw:
                    # 有些服务器返回 bytes
                    for chunk in fetched:
                        if isinstance(chunk, (bytes, bytearray)):
                            raw = bytes(chunk)
                            break
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
            msgid = _msg_ids(msg.get("Message-ID"))
            msg_key = msgid[0] if msgid else "sha1:" + hashlib.sha1(raw).hexdigest()[:20]
            if msg_key in seen:
                try:
                    conn.store(num, "+FLAGS", "\\Seen")
                except Exception:
                    pass
                continue
            seen.add(msg_key)
            _mark_seen(db, msg_key)
            sender = parseaddr(_decode(msg.get("From")))[1].strip().lower()
            if allowed and sender not in allowed:
                # 陌生人的邮件不改已读状态、不解析，继续留在收件箱
                continue
            ref_ids = _msg_ids(msg.get("In-Reply-To"), msg.get("References"))
            subject = _decode(msg.get("Subject"))
            mapping = db.email_map_for_reply(ref_ids + msgid, subject=subject)
            # 自己发出的提醒邮件也会出现在同一邮箱收件箱里：带 X-Personal-Alert 头，或
            # 自身 Message-ID 就是原邮件编号的，不是用户回复，跳过
            if str(msg.get("X-Personal-Alert") or "").strip():
                continue
            if mapping and any(mid == mapping.get("message_id") for mid in msgid):
                continue
            body = extract_text(msg)
            if not mapping or not mapping.get("alert_ids"):
                log.info("邮件评价：收到回复但找不到对应提醒邮件（主题=%s），跳过", subject[:60])
                continue
            alert_ids = mapping["alert_ids"]
            titles = mapping.get("titles") or []
            votes = parse_reply(body, total=len(alert_ids))
            consumed = strip_quoted(body)[:800]
            for idx, verdict, label in votes:
                if idx < 1 or idx > len(alert_ids):
                    continue
                aid = alert_ids[idx - 1]
                alert = db.get_alert(aid) if aid else None
                title = (alert or {}).get("title") or (titles[idx - 1] if idx - 1 < len(titles) else "")
                db.add_feedback(
                    alert_id=aid, item_id=(alert or {}).get("item_id", ""), title=title,
                    verdict=verdict, label=label, raw=consumed, message_id=msg_key,
                )
                added += 1
            if votes:
                # 只有成功读取到评价的回复才标为已读
                try:
                    conn.store(num, "+FLAGS", "\\Seen")
                except Exception:
                    pass
        if added:
            log.info("邮件评价：本次收到 %d 条反馈", added)
    except imaplib.IMAP4.error as e:
        log.warning("邮件评价读取失败（IMAP 登录/权限）：%s", str(e)[:180])
    except Exception as e:
        log.warning("邮件评价读取失败：%s: %s", type(e).__name__, str(e)[:180])
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return added


def prompt_text(db, positive_limit=5, negative_limit=8):
    """把最近的邮件评价整理成给模型看的筛选说明；没有反馈时返回空串。"""
    try:
        rows = db.list_feedback(limit=60)
    except Exception:
        return ""
    if not rows:
        return ""
    pos, neg, dup = [], [], []
    for r in rows:
        title = str(r.get("title") or "").strip()
        if not title:
            continue
        if int(r.get("verdict") or 0) > 0:
            if title not in pos:
                pos.append(title)
        elif r.get("label") == "重复":
            if title not in dup:
                dup.append(title)
        else:
            if title not in neg:
                neg.append(title)
    lines = ["【用户邮件回复评价（最近，务必据此调整筛选）】",
             "用户明确偏好：只关心“需要行动的事项”和“非常重要的事项”；单纯的认知提升/值得了解类内容没有意义。"]
    if pos:
        lines.append("用户评价“有用”的（同类方向优先、可多推）：")
        for t in pos[:positive_limit]:
            lines.append("- " + t[:80])
    if neg:
        lines.append("用户评价“没用/不关心”的（同类主题、同类来源或同一需求请降级或忽略，除非有全新且必须行动的变化）：")
        for t in neg[:negative_limit]:
            lines.append("- " + t[:80])
    if dup:
        lines.append("用户评价“重复/早看过”的（不要再推送同一内容或近似内容）：")
        for t in dup[:negative_limit]:
            lines.append("- " + t[:80])
    lines.append("注意：不要因为上述条目被否定就漏掉真正紧急的重大风险；只压制同一类泛信息或重复内容。")
    return "\n".join(lines)


def check_replies_safe(cfg, db):
    """调度器入口：任何异常都吞掉，绝不影响主服务。"""
    try:
        return check_replies(cfg, db)
    except Exception:
        log.exception("邮件评价轮询异常")
        return 0
