# -*- coding: utf-8 -*-
"""Windows 置顶弹窗（由 Notifier 以独立子进程启动，自动播放提示音并自动关闭）。

用法: python popup.py --level 88 --title "标题" --body-file "body.txt" --seconds 12 --sound 1
"""
import argparse
import os
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--level", type=int, default=60)
    ap.add_argument("--title", default="重要提醒")
    ap.add_argument("--body-file", default="")
    ap.add_argument("--seconds", type=int, default=12)
    ap.add_argument("--sound", type=int, default=1)
    ap.add_argument("--category", default="")
    args = ap.parse_args()

    body = ""
    if args.body_file and os.path.exists(args.body_file):
        try:
            with open(args.body_file, "r", encoding="utf-8") as f:
                body = f.read()
        except Exception:
            body = ""
        try:
            os.remove(args.body_file)
        except Exception:
            pass

    if args.sound:
        try:
            import winsound
            if args.level >= 85:
                for freq, dur in ((880, 180), (660, 180), (880, 260)):
                    winsound.Beep(freq, dur)
            else:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    try:
        import tkinter as tk
    except Exception as e:
        sys.stderr.write("tkinter unavailable: %r\n" % (e,))
        return

    try:
        root = tk.Tk()
        root.title("家庭重要信息提醒")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        if args.level >= 85:
            color = "#d93025"
        elif args.level >= 60:
            color = "#e8710a"
        else:
            color = "#1a73e8"
        w, h = 460, 340
        try:
            sw = root.winfo_screenwidth()
        except Exception:
            sw = 1366
        x = max(0, sw - w - 24)
        y = 48
        root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        root.configure(bg=color)

        frame = tk.Frame(root, bg="#ffffff")
        frame.place(x=6, y=6, width=w - 12, height=h - 12)

        head = tk.Label(
            frame, text="⚠ %d 分 · %s" % (args.level, args.title[:40]),
            bg=color, fg="white", font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w", justify="left", wraplength=w - 34, padx=10, pady=8,
        )
        head.place(x=0, y=0, width=w - 12)

        shown = body[:760] + ("…" if len(body) > 760 else "")
        txt = tk.Text(frame, wrap="word", font=("Microsoft YaHei UI", 10),
                      relief="flat", bg="#ffffff", bd=0, padx=10, pady=8)
        txt.place(x=0, y=52, width=w - 14, height=h - 12 - 52 - 30)
        txt.insert("1.0", shown)
        txt.configure(state="disabled")

        tip = tk.Label(frame, text="点击任意位置关闭 · %d 秒后自动关闭" % args.seconds,
                       fg="#888888", bg="#ffffff", font=("Microsoft YaHei UI", 8))
        tip.place(x=10, y=h - 12 - 24)

        for wdg in (root, frame, head, txt, tip):
            try:
                wdg.bind("<Button-1>", lambda e: root.destroy())
            except Exception:
                pass
        root.after(max(3, args.seconds) * 1000, lambda: (root.destroy() if root.winfo_exists() else None))
        root.mainloop()
    except Exception as e:
        sys.stderr.write("popup failed: %r\n" % (e,))


if __name__ == "__main__":
    main()
