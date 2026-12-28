# -*- coding: utf-8 -*-
"""统一 HTTP 抓取：urllib 优先，遇到 WAF/405 等回退到系统 curl；自动处理编码与重试。"""
import gzip
import json
import os
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
    "Connection": "close",
}
CURL = shutil.which("curl") or ("curl" if __import__("os").name == "nt" else None)


class Response:
    __slots__ = ("status", "text", "error", "url", "via", "headers")

    def __init__(self, status=None, text="", error="", url="", via="", headers=None):
        self.status = status
        self.text = text or ""
        self.error = error or ""
        self.url = url
        self.via = via
        self.headers = headers or {}

    @property
    def ok(self):
        return self.status is not None and 200 <= self.status < 300 and not self.error

    def json(self):
        try:
            return json.loads(self.text)
        except Exception:
            return None

    def __repr__(self):
        return "Response(status=%r, len=%d, via=%s, error=%r)" % (
            self.status, len(self.text), self.via, self.error[:80])


def _decode(raw, content_type=""):
    encs = []
    ct = (content_type or "").lower()
    for e in ("utf-8", "gbk", "gb18030", "big5"):
        if e in ct:
            encs.append(e)
            break
    encs += ["utf-8", "gb18030", "gbk"]
    seen = set()
    for e in encs:
        if e in seen:
            continue
        seen.add(e)
        try:
            return raw.decode(e)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _ssl_ctx(verify=True):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _urllib_once(url, method, data, headers, timeout, verify):
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx(verify)) as r:
        raw = r.read()
        enc = (r.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        elif enc == "deflate":
            try:
                raw = zlib.decompress(raw)
            except Exception:
                pass
        hs = {k.lower(): v for k, v in r.headers.items()}
        text = _decode(raw, hs.get("content-type", ""))
        return Response(r.status, text, "", r.geturl(), "urllib", hs)


def _curl_once(url, method, data, headers, timeout, verify):
    if not CURL:
        return Response(None, "", "urllib 失败且系统没有 curl 可回退")
    tmp = None
    cmd = [CURL, "-sS", "-L", "--compressed", "-m", str(int(timeout)),
           "-A", headers.get("User-Agent", UA), "-w", "\n__HTTP_STATUS__%{http_code}"]
    if not verify:
        cmd.append("-k")
    for k, v in headers.items():
        if k.lower() in ("user-agent", "content-length", "connection"):
            continue
        cmd += ["-H", "%s: %s" % (k, v)]
    if method != "GET":
        cmd += ["-X", method]
    if data is not None:
        cmd += ["--data-binary", "@-"]
    cmd.append(url)
    try:
        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW：避免每次请求闪出小黑框
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout + 8,
                           creationflags=creationflags)
        raw = p.stdout or b""
        status = None
        marker = b"\n__HTTP_STATUS__"
        i = raw.rfind(marker)
        if i >= 0:
            try:
                status = int(raw[i + len(marker):].strip()[:3])
            except Exception:
                status = None
            raw = raw[:i]
        err = ""
        if status is None:
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[:300] or "curl 未返回状态码"
        text = _decode(raw)
        return Response(status, text, err, url, "curl")
    except subprocess.TimeoutExpired:
        return Response(None, "", "curl 超时(%ss)" % timeout)
    except Exception as e:
        return Response(None, "", "curl 异常: %r" % (e,))


def _once(url, method, data, hdrs, timeout, verify, allow_curl, prefer_curl):
    """执行一次请求：默认优先系统 curl（比 Windows 下 urllib 快很多且不易被 WAF 拦截），urllib 兜底。"""
    if allow_curl and prefer_curl and CURL:
        resp = _curl_once(url, method, data, hdrs, timeout, verify)
        if resp.status is not None:
            return resp
    try:
        resp = _urllib_once(url, method, data, hdrs, timeout, verify)
        if allow_curl and not prefer_curl and CURL and resp.status in (403, 405, 412, 429, 503):
            cresp = _curl_once(url, method, data, hdrs, timeout, verify)
            if cresp.status is not None:
                return cresp
        return resp
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        resp = Response(e.code, body, "HTTP %s" % e.code, url, "urllib")
        if allow_curl and CURL and (e.code in (403, 405, 412, 429, 500, 502, 503) or not prefer_curl):
            cresp = _curl_once(url, method, data, hdrs, timeout, verify)
            if cresp.status is not None:
                return cresp
        return resp
    except Exception as e:
        return Response(None, "", "%s: %s" % (type(e).__name__, str(e)[:200]), url, "urllib")


def fetch(url, method="GET", data=None, headers=None, timeout=15, verify=True,
          retries=1, allow_curl=True, json_body=None, prefer_curl=True):
    """抓取 URL，返回 Response。

    data: bytes/str；json_body: dict 会自动 JSON 序列化并加 Content-Type。
    默认优先使用系统 curl（Windows 10+ 自带），失败/不存在时回退 urllib。
    """
    hdrs = dict(DEFAULT_HEADERS)
    if headers:
        for k, v in headers.items():
            # 大小写不敏感合并
            for ek in list(hdrs):
                if ek.lower() == k.lower():
                    hdrs.pop(ek)
            hdrs[k] = v
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    if isinstance(data, str):
        data = data.encode("utf-8")
    last = Response(None, "", "not tried")
    for attempt in range(max(1, retries + 1)):
        resp = _once(url, method, data, hdrs, timeout, verify, allow_curl, prefer_curl)
        last = resp
        # 状态码正常或明确的客户端错误（4xx）不需要重试；超时/网络错误/5xx 可重试
        if resp.status is not None and (200 <= resp.status < 500):
            return resp
        if attempt < retries:
            time.sleep(0.8 * (attempt + 1))
    return last


def parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def qs_join(base, params):
    sep = "&" if "?" in base else "?"
    return base + sep + urllib.parse.urlencode(params)
