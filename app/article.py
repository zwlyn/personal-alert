# -*- coding: utf-8 -*-
"""Bounded detail fetch for trustworthy public sources; never treat navigation as facts."""
from html.parser import HTMLParser
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .policy import trust_url, trusted_action_url
from .http_client import UA, _decode

MAX_BYTES = 750_000

class _TrustedRedirect(HTTPRedirectHandler):
    def __init__(self, allowed=trust_url):
        super().__init__()
        self.allowed=allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allowed(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class _ArticleParser(HTMLParser):
    VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    SKIP = {"script","style","nav","header","footer","aside","noscript"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack=[]
        self.sections=[]
    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        a=dict(attrs)
        names=(a.get("id","") + " " + a.get("class","")).lower()
        skip = tag in self.SKIP or any(x in names.split() for x in ("nav","footer","header","breadcrumb","sidebar"))
        match = tag in ("article","main") or (tag in ("div","section","td") and
                 (any(x in names.split() for x in ("article","content","detail","article-content","article_body")) or any(x in names for x in ("trs_editor","article-content","article_content","articlebody",
                                           "article-body","detail-content","detail_content","content-body",
                                           "contentbox","zoom","artibody","articlecon","contenttext"))))
        parent_skip=any(f[1] for f in self.stack)
        self.stack.append((tag,skip or parent_skip, [] if match and not skip and not parent_skip else None))
    def handle_endtag(self,tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                for _,_,buf in self.stack[i:]:
                    if buf is not None:
                        self.sections.append(" ".join(buf))
                self.stack=self.stack[:i]
                break
    def handle_data(self,data):
        if any(f[1] for f in self.stack):
            return
        t=" ".join(data.split())
        if t:
            for _,_,buf in self.stack:
                if buf is not None:
                    buf.append(t)

def extract_body(html):
    p=_ArticleParser()
    p.feed(html or "")
    for _,_,buf in p.stack:
        if buf is not None:
            p.sections.append(" ".join(buf))
    best=max(p.sections,key=len,default="")
    return best[:10000] if len(best)>=35 else ""

def fetch_detail(url,timeout=8):
    if not trust_url(url):
        return ""
    try:
        # Never let an actionable-source redirect silently downgrade to a knowledge-only domain.
        allowed=trusted_action_url if trusted_action_url(url) else trust_url
        op=build_opener(_TrustedRedirect(allowed))
        with op.open(Request(url,headers={"User-Agent":UA,"Accept":"text/html"}),timeout=timeout) as r:
            if not allowed(r.geturl()) or "html" not in r.headers.get("Content-Type","").lower():
                return ""
            raw=r.read(MAX_BYTES+1)
            if len(raw)>MAX_BYTES:
                return ""
            return extract_body(_decode(raw,r.headers.get("Content-Type","")))
    except Exception:
        return ""
