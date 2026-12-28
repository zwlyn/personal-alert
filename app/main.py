# -*- coding: utf-8 -*-
"""家庭重要信息预警助手 · 入口

用法：
    python app/main.py                # 启动 Web 看板 + 24 小时值守调度
    python app/main.py --no-browser   # 不自动打开浏览器
    python app/main.py --port 8765
"""
import argparse
import logging
import logging.handlers
import os
import sys
import threading
import webbrowser


def _bootstrap_path():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    if root not in sys.path:
        sys.path.insert(0, root)


_bootstrap_path()

from app import __version__  # noqa: E402
from app.config import LOG_DIR, Config  # noqa: E402
from app.db import DB  # noqa: E402
from app.notify import Notifier  # noqa: E402
from app.scheduler import Scheduler  # noqa: E402
from app.web import Ctx, WebServer  # noqa: E402


def setup_logging(verbose=False):
    os.makedirs(LOG_DIR, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "app.log"), maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stderr is not None:
        try:
            sh = logging.StreamHandler(sys.stderr)
            sh.setFormatter(fmt)
            root.addHandler(sh)
        except Exception:
            pass


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="家庭重要信息预警助手（德清 · 24 小时值守）")
    ap.add_argument("--host", default=None, help="Web 监听地址（默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=None, help="Web 端口（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    ap.add_argument("--verbose", action="store_true", help="输出调试日志")
    args = ap.parse_args(argv)

    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(errors="replace")
        except Exception:
            pass

    cfg = Config()
    setup_logging(args.verbose)
    log = logging.getLogger("alert.main")
    db = DB()
    notifier = Notifier(cfg.get, db)
    stop_event = threading.Event()
    sched = Scheduler(cfg, db, notifier)
    ctx = Ctx(cfg, db, sched, notifier, stop_event, version=__version__)

    web_cfg = cfg.plain().get("web") or {}
    host = args.host or web_cfg.get("host") or "127.0.0.1"
    port = int(args.port or web_cfg.get("port") or 8765)
    try:
        server = WebServer(ctx, host, port)
    except OSError as e:
        log.error("无法启动 Web 服务 %s:%s：%s。端口可能被占用，程序可能已经在运行；"
                  "请直接访问 http://%s:%s/", host, port, e,
                  "127.0.0.1" if host in ("0.0.0.0", "::") else host, port)
        db.close()
        return 2

    server.start()
    sched.start()
    url = "http://%s:%s/" % ("127.0.0.1" if host in ("0.0.0.0", "::") else host, port)
    log.info("家庭重要信息预警助手 v%s 已启动：%s", __version__, url)
    log.info("配置文件：%s", cfg.path)
    log.info("数据库：%s", db.path)
    if not args.no_browser and web_cfg.get("open_browser", True):
        threading.Timer(1.2, _open_browser, args=(url,)).start()

    try:
        while not stop_event.wait(1.0):
            if not sched.is_alive():
                log.error("调度线程意外退出，进程结束")
                break
    except KeyboardInterrupt:
        log.info("收到 Ctrl+C，正在停止…")
    finally:
        stop_event.set()
        sched.stop()
        try:
            sched.join(timeout=5)
        except Exception:
            pass
        server.stop()
        db.close()
        log.info("已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
