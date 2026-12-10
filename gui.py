#!/usr/bin/env python3
"""
NGA -阿狼- 发言高频监控桌面图形界面（基于 Python 内置 Tkinter，支持 PyInstaller 单文件打包）。
"""

from __future__ import annotations

import ctypes
from datetime import datetime
import logging
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any
import webbrowser

try:
    import winsound
except ImportError:  # 非 Windows 环境兼容
    winsound = None  # type: ignore[assignment]

import watcher


class QueueLogHandler(logging.Handler):
    """将日志线程安全地转发到 Tkinter 主线程队列。"""

    def __init__(self, ui_queue: "queue.Queue[tuple[str, Any]]") -> None:
        super().__init__()
        self.ui_queue = ui_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.ui_queue.put(("log", (record.levelname, msg)))
        except Exception:
            pass


def enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class NgaWatcherApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.base_dir = watcher.get_app_dir()
        self.config_path = self.base_dir / "config.json"
        self.state_path = self.base_dir / "state.json"
        self.logs_dir = self.base_dir / "logs"

        self.ui_queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self.logger = watcher.setup_logging(self.logs_dir / "watcher.log")
        q_handler = QueueLogHandler(self.ui_queue)
        q_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
        self.logger.addHandler(q_handler)

        self.cfg: dict[str, Any] = watcher.load_config(self.config_path)
        self.state: dict[str, Any] = watcher.load_state(self.state_path)

        self.monitor_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.is_monitoring = False
        self.next_check_ts: float = 0.0
        self.link_counter = 0

        self._setup_window()
        self._init_vars()
        self._build_ui()
        self._load_cfg_into_vars()
        self._update_baseline_label()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_ui_queue)
        self.root.after(1000, self._tick_countdown)

        self.logger.info("程序就绪，配置目录：%s", self.base_dir)
        if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
            self.logger.warning("尚未填写有效的 NGA UID 和 CID，请在上方填写后点击“保存并开始监控”。")
        elif bool(self.cfg.get("gui_auto_start", True)):
            self.root.after(400, self._start_monitoring)

    def _setup_window(self) -> None:
        self.root.title("NGA -阿狼- 发言高频监控工具")
        self.root.geometry("980x760")
        self.root.minsize(840, 640)
        self.root.configure(bg="#F1F5F9")

        style = ttk.Style()
        try:
            style.theme_use("vista" if os.name == "nt" else "clam")
        except Exception:
            pass

        default_font = ("Microsoft YaHei UI", 9)
        style.configure(".", font=default_font)
        style.configure("TFrame", background="#F1F5F9")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabel", background="#FFFFFF", foreground="#1E293B")
        style.configure("Bg.TLabel", background="#F1F5F9", foreground="#334155")
        style.configure("TCheckbutton", background="#FFFFFF", foreground="#1E293B")
        style.configure("TNotebook", background="#F1F5F9")
        style.configure("TNotebook.Tab", padding=(12, 5), font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 9, "bold"))

    def _init_vars(self) -> None:
        self.var_uid = tk.StringVar()
        self.var_cid = tk.StringVar()
        self.var_show_cid = tk.BooleanVar(value=False)

        self.var_tid = tk.StringVar()
        self.var_author_id = tk.StringVar()
        self.var_trade_min = tk.StringVar()
        self.var_trade_max = tk.StringVar()
        self.var_off_min = tk.StringVar()
        self.var_off_max = tk.StringVar()

        self.var_mute_chat = tk.BooleanVar(value=True)
        self.var_win_toast = tk.BooleanVar(value=True)
        self.var_sound = tk.BooleanVar(value=True)
        self.var_auto_start = tk.BooleanVar(value=True)

        self.var_bark = tk.StringVar()
        self.var_feishu = tk.StringVar()
        self.var_dingtalk = tk.StringVar()
        self.var_wecom = tk.StringVar()
        self.var_pushplus = tk.StringVar()
        self.var_serverchan = tk.StringVar()

        self.var_status = tk.StringVar(value="● 未启动")
        self.var_countdown = tk.StringVar(value="下次检查：--")
        self.var_baseline = tk.StringVar(value="当前基线：未初始化")

    def _build_ui(self) -> None:
        # ===== 顶部状态栏 =====
        header = tk.Frame(self.root, bg="#0F172A", padx=16, pady=10)
        header.pack(fill=tk.X)

        tk.Label(
            header,
            text="NGA -阿狼- 发言高频监控",
            bg="#0F172A",
            fg="#F8FAFC",
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(side=tk.LEFT)

        self.lbl_status = tk.Label(
            header,
            textvariable=self.var_status,
            bg="#334155",
            fg="#E2E8F0",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=10,
            pady=3,
        )
        self.lbl_status.pack(side=tk.LEFT, padx=(14, 0))

        tk.Label(
            header,
            textvariable=self.var_countdown,
            bg="#0F172A",
            fg="#94A3B8",
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.RIGHT)

        tk.Label(
            header,
            textvariable=self.var_baseline,
            bg="#0F172A",
            fg="#CBD5E1",
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.RIGHT, padx=(0, 18))

        # ===== 主容器 =====
        main = ttk.Frame(self.root, padding=(12, 10, 12, 10))
        main.pack(fill=tk.BOTH, expand=True)

        # ===== 上半区：配置 Notebook =====
        cfg_nb = ttk.Notebook(main)
        cfg_nb.pack(fill=tk.X, pady=(0, 8))

        # --- Tab 1: 账号与高频参数 ---
        tab_basic = ttk.Frame(cfg_nb, style="Card.TFrame", padding=(14, 10))
        cfg_nb.add(tab_basic, text="账号（UID / CID）与监控设置")

        # 第 1 行：UID / CID
        row1 = ttk.Frame(tab_basic, style="Card.TFrame")
        row1.pack(fill=tk.X, pady=3)

        ttk.Label(row1, text="NGA 账号 UID：", width=14).pack(side=tk.LEFT)
        ttk.Entry(row1, textvariable=self.var_uid, width=18).pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(row1, text="NGA 登录 CID：").pack(side=tk.LEFT)
        self.entry_cid = ttk.Entry(row1, textvariable=self.var_cid, width=42, show="*")
        self.entry_cid.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))

        ttk.Checkbutton(
            row1,
            text="显示",
            variable=self.var_show_cid,
            command=self._toggle_cid_visibility,
        ).pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(row1, text="如何获取?", width=9, command=self._show_cookie_help).pack(side=tk.LEFT)

        # 第 2 行：TID / 作者 UID / 轮询间隔
        row2 = ttk.Frame(tab_basic, style="Card.TFrame")
        row2.pack(fill=tk.X, pady=5)

        ttk.Label(row2, text="目标帖子 TID：", width=14).pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_tid, width=12).pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(row2, text="作者 UID：").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_author_id, width=10).pack(side=tk.LEFT, padx=(4, 16))

        ttk.Label(row2, text="交易时段间隔(秒)：").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_trade_min, width=5).pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="~").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_trade_max, width=5).pack(side=tk.LEFT, padx=(2, 16))

        ttk.Label(row2, text="非交易时段(秒)：").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_off_min, width=5).pack(side=tk.LEFT, padx=2)
        ttk.Label(row2, text="~").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.var_off_max, width=5).pack(side=tk.LEFT, padx=2)

        # 第 3 行：开关选项
        row3 = ttk.Frame(tab_basic, style="Card.TFrame")
        row3.pack(fill=tk.X, pady=(4, 2))

        ttk.Checkbutton(
            row3,
            text="静音 [闲聊/追剧] 推送（所有发言仍自动写入本地存档）",
            variable=self.var_mute_chat,
        ).pack(side=tk.LEFT, padx=(0, 18))

        ttk.Checkbutton(
            row3,
            text="开启 Windows 桌面右下角弹窗",
            variable=self.var_win_toast,
        ).pack(side=tk.LEFT, padx=(0, 18))

        ttk.Checkbutton(
            row3,
            text="新发言播放提示音",
            variable=self.var_sound,
        ).pack(side=tk.LEFT, padx=(0, 18))

        ttk.Checkbutton(
            row3,
            text="打开软件自动开始监控",
            variable=self.var_auto_start,
        ).pack(side=tk.LEFT)

        # --- Tab 2: 手机推送渠道 ---
        tab_push = ttk.Frame(cfg_nb, style="Card.TFrame", padding=(14, 10))
        cfg_nb.add(tab_push, text="手机推送渠道（选填，留空即关闭）")

        push_fields = [
            ("iPhone Bark URL：", self.var_bark, "飞书 Webhook：", self.var_feishu),
            ("钉钉 Webhook（关键词填 阿狼）：", self.var_dingtalk, "企业微信 Webhook：", self.var_wecom),
            ("微信 PushPlus Token：", self.var_pushplus, "Server酱 Max/Turbo Key：", self.var_serverchan),
        ]
        for r_idx, (l1, v1, l2, v2) in enumerate(push_fields):
            ttk.Label(tab_push, text=l1).grid(row=r_idx, column=0, sticky=tk.W, pady=3, padx=(0, 4))
            ttk.Entry(tab_push, textvariable=v1, width=34).grid(row=r_idx, column=1, sticky=tk.EW, pady=3, padx=(0, 14))
            ttk.Label(tab_push, text=l2).grid(row=r_idx, column=2, sticky=tk.W, pady=3, padx=(0, 4))
            ttk.Entry(tab_push, textvariable=v2, width=34).grid(row=r_idx, column=3, sticky=tk.EW, pady=3)
        tab_push.columnconfigure(1, weight=1)
        tab_push.columnconfigure(3, weight=1)

        # ===== 中间操作按钮栏 =====
        actions = ttk.Frame(main)
        actions.pack(fill=tk.X, pady=(0, 8))

        self.btn_toggle = tk.Button(
            actions,
            text="▶ 保存并开始高频监控",
            bg="#059669",
            fg="#FFFFFF",
            activebackground="#047857",
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=14,
            pady=6,
            cursor="hand2",
            command=self._toggle_monitoring,
        )
        self.btn_toggle.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(actions, text="保存配置", command=self._save_only).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text="立即检查一次", command=self._trigger_check_now).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text="查看最新 3 条", command=self._fetch_latest_preview).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text="测试推送", command=self._test_notify).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text="打开存档目录", command=self._open_logs_dir).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(actions, text="清空发言列表", command=self._clear_feed).pack(side=tk.RIGHT, padx=4)

        # ===== 下半区：实时发言流 + 运行日志 =====
        out_nb = ttk.Notebook(main)
        out_nb.pack(fill=tk.BOTH, expand=True)

        tab_feed = ttk.Frame(out_nb, style="Card.TFrame", padding=6)
        out_nb.add(tab_feed, text="实时发言流")

        self.txt_feed = scrolledtext.ScrolledText(
            tab_feed,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 10),
            bg="#FFFFFF",
            fg="#0F172A",
            relief=tk.FLAT,
            padx=10,
            pady=8,
            state=tk.DISABLED,
        )
        self.txt_feed.pack(fill=tk.BOTH, expand=True)
        self._configure_feed_tags()

        tab_log = ttk.Frame(out_nb, style="Card.TFrame", padding=6)
        out_nb.add(tab_log, text="运行日志")

        self.txt_log = scrolledtext.ScrolledText(
            tab_log,
            wrap=tk.WORD,
            font=("Consolas", 9),
            bg="#0F172A",
            fg="#E2E8F0",
            relief=tk.FLAT,
            padx=10,
            pady=8,
            state=tk.DISABLED,
        )
        self.txt_log.pack(fill=tk.BOTH, expand=True)
        self.txt_log.tag_configure("INFO", foreground="#CBD5E1")
        self.txt_log.tag_configure("WARNING", foreground="#FBBF24")
        self.txt_log.tag_configure("ERROR", foreground="#F87171")

    def _configure_feed_tags(self) -> None:
        self.txt_feed.tag_configure("badge_market", background="#DC2626", foreground="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"))
        self.txt_feed.tag_configure("badge_chat", background="#64748B", foreground="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"))
        self.txt_feed.tag_configure("header", foreground="#0F172A", font=("Microsoft YaHei UI", 10, "bold"))
        self.txt_feed.tag_configure("meta", foreground="#64748B", font=("Microsoft YaHei UI", 9))
        self.txt_feed.tag_configure("quote", background="#F1F5F9", foreground="#475569", lmargin1=14, lmargin2=14, rmargin=14, font=("Microsoft YaHei UI", 9))
        self.txt_feed.tag_configure("body", foreground="#0F172A", font=("Microsoft YaHei UI", 10), spacing1=3, spacing3=4)
        self.txt_feed.tag_configure("sep", foreground="#CBD5E1")

    def _toggle_cid_visibility(self) -> None:
        self.entry_cid.configure(show="" if self.var_show_cid.get() else "*")

    def _load_cfg_into_vars(self) -> None:
        uid, cid = watcher.extract_uid_cid(str(self.cfg.get("nga_cookie", "")))
        self.var_uid.set(uid)
        self.var_cid.set(cid)
        self.var_tid.set(str(self.cfg.get("tid", 47288722)))
        self.var_author_id.set(str(self.cfg.get("author_id", 150058)))

        poll = self.cfg.get("polling", {})
        self.var_trade_min.set(str(poll.get("trading_interval_min_sec", 18)))
        self.var_trade_max.set(str(poll.get("trading_interval_max_sec", 28)))
        self.var_off_min.set(str(poll.get("off_hours_interval_min_sec", 300)))
        self.var_off_max.set(str(poll.get("off_hours_interval_max_sec", 600)))

        self.var_mute_chat.set(bool(self.cfg.get("mute_chat_push", True)))
        self.var_auto_start.set(bool(self.cfg.get("gui_auto_start", True)))
        notify = self.cfg.get("notify", {})
        self.var_win_toast.set(bool(notify.get("windows_toast", True)))
        self.var_sound.set(bool(notify.get("sound_alert", True)))

        self.var_bark.set(str(notify.get("bark_url", "")))
        self.var_feishu.set(str(notify.get("feishu_webhook", "")))
        self.var_dingtalk.set(str(notify.get("dingtalk_webhook", "")))
        self.var_wecom.set(str(notify.get("wecom_webhook", "")))
        self.var_pushplus.set(str(notify.get("pushplus_token", "")))
        self.var_serverchan.set(str(notify.get("serverchan_sendkey", "")))

    def _collect_cfg_from_vars(self) -> dict[str, Any] | None:
        try:
            tid = int(self.var_tid.get().strip())
            author_id = int(self.var_author_id.get().strip())
            t_min = max(10, int(self.var_trade_min.get().strip()))
            t_max = max(t_min, int(self.var_trade_max.get().strip()))
            o_min = max(60, int(self.var_off_min.get().strip()))
            o_max = max(o_min, int(self.var_off_max.get().strip()))
        except ValueError:
            messagebox.showerror("参数格式错误", "帖子 TID、作者 UID 和轮询间隔秒数必须是正整数。")
            return None

        cookie_str = watcher.build_cookie_string(
            self.var_uid.get(),
            self.var_cid.get(),
            extra_cookie=str(self.cfg.get("nga_cookie", "")),
        )

        new_cfg = dict(self.cfg)
        new_cfg["tid"] = tid
        new_cfg["author_id"] = author_id
        new_cfg["nga_cookie"] = cookie_str
        new_cfg["mute_chat_push"] = bool(self.var_mute_chat.get())
        new_cfg["gui_auto_start"] = bool(self.var_auto_start.get())
        old_poll = dict(self.cfg.get("polling", {}))
        old_poll.update({
            "trading_interval_min_sec": t_min,
            "trading_interval_max_sec": t_max,
            "off_hours_interval_min_sec": o_min,
            "off_hours_interval_max_sec": o_max,
        })
        new_cfg["polling"] = old_poll
        old_notify = dict(self.cfg.get("notify", {}))
        old_notify.update({
            "windows_toast": bool(self.var_win_toast.get()),
            "sound_alert": bool(self.var_sound.get()),
            "bark_url": self.var_bark.get().strip(),
            "feishu_webhook": self.var_feishu.get().strip(),
            "dingtalk_webhook": self.var_dingtalk.get().strip(),
            "wecom_webhook": self.var_wecom.get().strip(),
            "pushplus_token": self.var_pushplus.get().strip(),
            "serverchan_sendkey": self.var_serverchan.get().strip(),
        })
        new_cfg["notify"] = old_notify
        return new_cfg

    def _save_config_ui(self, silent: bool = False) -> bool:
        new_cfg = self._collect_cfg_from_vars()
        if new_cfg is None:
            return False
        self.cfg = new_cfg
        watcher.save_config(self.config_path, self.cfg)
        if not silent:
            self.logger.info("配置已保存到 %s", self.config_path)
        return True

    def _save_only(self) -> None:
        if self._save_config_ui():
            messagebox.showinfo("保存成功", "配置已保存到同目录下的 config.json。")

    def _show_cookie_help(self) -> None:
        help_text = (
            "获取自己 NGA 账号 UID 与 CID 的步骤（约 30 秒）：\n\n"
            "1. 在电脑浏览器（Chrome / Edge）打开并登录 https://bbs.nga.cn\n"
            "2. 按 F12 打开开发者工具 → 顶部切到 Application（应用）\n"
            "3. 左侧展开 Cookies → 点击 https://bbs.nga.cn\n"
            "4. 在列表里找到这两个字段，把对应的 Value 复制到本软件即可：\n"
            "   • ngaPassportUid  → 填到“NGA 账号 UID”\n"
            "   • ngaPassportCid  → 填到“NGA 登录 CID”\n\n"
            "提示：配置仅保存在你本机同目录的 config.json，不会上传到任何第三方服务器。"
        )
        messagebox.showinfo("如何获取 NGA UID 和 CID", help_text)

    def _toggle_monitoring(self) -> None:
        if self.is_monitoring:
            self._stop_monitoring()
        else:
            self._start_monitoring()

    def _start_monitoring(self) -> None:
        if not self._save_config_ui(silent=True):
            return
        if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
            messagebox.showwarning(
                "请先填写 UID 和 CID",
                "请先在上方填写你的 NGA 账号 UID 和登录 CID，再启动监控。\n\n不知道怎么找？点击右侧“如何获取?”查看 30 秒教程。",
            )
            return

        self.stop_event.clear()
        self.wake_event.clear()
        self.is_monitoring = True
        self.btn_toggle.configure(text="■ 停止监控", bg="#DC2626", activebackground="#B91C1C")
        self._set_status("● 正在启动...", "#059669", "#FFFFFF")

        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

    def _stop_monitoring(self) -> None:
        self.is_monitoring = False
        self.stop_event.set()
        self.wake_event.set()
        self.next_check_ts = 0.0
        self.btn_toggle.configure(text="▶ 保存并开始高频监控", bg="#059669", activebackground="#047857")
        self._set_status("● 已停止", "#334155", "#E2E8F0")
        self.var_countdown.set("下次检查：--")
        self.logger.info("监控已停止。")

    def _trigger_check_now(self) -> None:
        if not self._save_config_ui(silent=True):
            return
        if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
            messagebox.showwarning("请先填写 UID 和 CID", "请先填写 NGA UID 和 CID 再检查。")
            return
        if self.is_monitoring:
            self.logger.info("收到手动指令：立即触发一次检查...")
            self.wake_event.set()
        else:
            threading.Thread(target=self._run_single_check_worker, daemon=True).start()

    def _run_single_check_worker(self) -> None:
        archive_path = self.logs_dir / f"alang_tid{self.cfg['tid']}.md"
        try:
            new_posts = watcher.check_once(self.cfg, self.state, archive_path, self.logger)
            watcher.save_state(self.state_path, self.state)
            self.ui_queue.put(("baseline", None))
            if new_posts:
                self.ui_queue.put(("posts", (new_posts, False)))
        except Exception as exc:
            self.logger.error("单次检查失败：%s", exc)

    def _fetch_latest_preview(self) -> None:
        if not self._save_config_ui(silent=True):
            return
        if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
            messagebox.showwarning("请先填写 UID 和 CID", "请先填写 NGA UID 和 CID 再查看最新发言。")
            return
        self.logger.info("正在拉取最新 3 条发言预览（不影响基线状态）...")
        threading.Thread(target=self._preview_worker, daemon=True).start()

    def _preview_worker(self) -> None:
        try:
            res = watcher.fetch_nga_page(
                tid=int(self.cfg["tid"]),
                author_id=int(self.cfg["author_id"]),
                page="e",
                cookie=str(self.cfg.get("nga_cookie", "")),
            )
            latest = res.posts[-3:]
            self.logger.info(
                "拉取成功：《%s》第 %d 页，展示最新 %d 条。",
                res.thread_title,
                res.current_page,
                len(latest),
            )
            self.ui_queue.put(("posts", (latest, True)))
        except Exception as exc:
            self.logger.error("预览拉取失败：%s", exc)
            self.ui_queue.put(("error_dialog", ("拉取失败", str(exc))))

    def _test_notify(self) -> None:
        if not self._save_config_ui(silent=True):
            return

        def worker() -> None:
            title = "[测试] NGA 阿狼监控通知已连通"
            body = (
                "如果你看到了这条消息，说明当前通知渠道已配置成功！\n"
                f"监控帖子：tid={self.cfg['tid']} | 作者 UID={self.cfg['author_id']}\n"
                f"测试时间：{datetime.now(watcher.BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}"
            )
            url = f"https://bbs.nga.cn/read.php?tid={self.cfg['tid']}&authorid={self.cfg['author_id']}"
            channels = watcher.send_notifications(title, body, url, self.cfg.get("notify", {}), self.logger)
            if self.cfg.get("notify", {}).get("sound_alert", True) and winsound is not None:
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
            self.logger.info("测试推送已发送至：%s", ", ".join(channels) if channels else "仅界面提示")

        threading.Thread(target=worker, daemon=True).start()

    def _open_logs_dir(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(self.logs_dir))  # type: ignore[attr-defined]
            else:
                webbrowser.open(self.logs_dir.as_uri())
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    def _clear_feed(self) -> None:
        self.txt_feed.configure(state=tk.NORMAL)
        self.txt_feed.delete("1.0", tk.END)
        self.txt_feed.configure(state=tk.DISABLED)

    def _monitor_loop(self) -> None:
        tracker = watcher.FailureTracker()
        self.logger.info(
            "后台高频监控已启动：tid=%s | author_id=%s",
            self.cfg["tid"],
            self.cfg["author_id"],
        )

        while not self.stop_event.is_set():
            now_bj = datetime.now(watcher.BEIJING_TZ)
            archive_path = self.logs_dir / f"alang_tid{self.cfg['tid']}.md"
            is_trading = watcher.is_a_share_trading_time(now_bj)
            if is_trading:
                self.ui_queue.put(("status", ("● 交易时段高频监控中", "#059669", "#FFFFFF")))
            else:
                self.ui_queue.put(("status", ("● 非交易时段低频监控中", "#2563EB", "#FFFFFF")))

            try:
                new_posts = watcher.check_once(self.cfg, self.state, archive_path, self.logger)
                watcher.save_state(self.state_path, self.state)
                self.ui_queue.put(("baseline", None))
                if new_posts:
                    self.ui_queue.put(("posts", (new_posts, False)))
                tracker.record_success(self.cfg, self.logger)
                now_after = datetime.now(watcher.BEIJING_TZ)
                if watcher.is_burst_mode_active(self.cfg, now_after, state=self.state):
                    self.ui_queue.put(("status", ("● 连发爆发跟盯中 (10~15s)", "#D97706", "#FFFFFF")))
                sleep_sec = watcher.compute_next_sleep_seconds(self.cfg, now_after, state=self.state)
            except watcher.NgaAuthOrLimitError as exc:
                self.logger.error("触发安全保护：%s", exc)
                if exc.requires_pause:
                    watcher.send_notifications(
                        "[报警] NGA 阿狼监控已自动暂停",
                        f"{exc}\n\n请更新 UID/CID 后重新点击开始监控。",
                        f"https://bbs.nga.cn/read.php?tid={self.cfg['tid']}&authorid={self.cfg['author_id']}",
                        self.cfg.get("notify", {}),
                        self.logger,
                        level="timeSensitive",
                    )
                    self.ui_queue.put(("paused_error", str(exc)))
                    return
                err_cnt = tracker.record_error(str(exc), self.cfg, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=True)
                self.logger.warning("限流退避（第 %d 次），等待 %d 秒后再试。", err_cnt, sleep_sec)
            except watcher.NgaFetchError as exc:
                err_cnt = tracker.record_error(str(exc), self.cfg, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=False)
                self.logger.warning("抓取异常（第 %d 次）：%s；%d 秒后重试。", err_cnt, exc, sleep_sec)
            except Exception as exc:
                err_cnt = tracker.record_error(str(exc), self.cfg, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=False)
                self.logger.error("未知异常（第 %d 次）：%s；%d 秒后重试。", err_cnt, exc, sleep_sec)

            self.next_check_ts = time.time() + sleep_sec
            self.wake_event.clear()
            self.wake_event.wait(timeout=sleep_sec)

    def _set_status(self, text: str, bg: str, fg: str) -> None:
        self.var_status.set(text)
        self.lbl_status.configure(bg=bg, fg=fg)

    def _update_baseline_label(self) -> None:
        last_pid = int(self.state.get("last_pid", 0))
        if last_pid > 0:
            self.var_baseline.set(f"当前基线 pid：{last_pid}")
        else:
            self.var_baseline.set("当前基线：首次运行自动初始化")

    def _append_posts_to_feed(self, posts: list[watcher.NgaPost], is_preview: bool) -> None:
        self.txt_feed.configure(state=tk.NORMAL)
        should_beep = False
        mute_chat = bool(self.cfg.get("mute_chat_push", True))

        for p in posts:
            tag_badge = "badge_market" if p.category == "盘面" else "badge_chat"
            prefix = "预览·" if is_preview else ("补充编辑·" if p.is_edited else ("重点·" if p.is_urgent else ""))
            prefix_label = f" {prefix}{p.category} "
            self.txt_feed.insert(tk.END, prefix_label, tag_badge)
            self.txt_feed.insert(tk.END, f"  {p.author_name} #{p.lou}  ", "header")
            self.txt_feed.insert(tk.END, f"({p.post_date})\n", "meta")

            if p.quote_text:
                who = p.quote_author or "楼友"
                self.txt_feed.insert(tk.END, f"回复 [{who}]：{p.quote_text}\n", "quote")

            self.txt_feed.insert(tk.END, f"{p.body_text}\n", "body")
            if p.market_snapshot:
                self.txt_feed.insert(tk.END, f"行情：{p.market_snapshot}\n", "meta")

            # 可点击原楼超链接
            self.link_counter += 1
            link_tag = f"link_{self.link_counter}"
            self.txt_feed.tag_configure(link_tag, foreground="#2563EB", underline=True, font=("Microsoft YaHei UI", 9))
            self.txt_feed.tag_bind(link_tag, "<Button-1>", lambda _e, u=p.url: webbrowser.open(u))
            self.txt_feed.tag_bind(link_tag, "<Enter>", lambda _e: self.txt_feed.configure(cursor="hand2"))
            self.txt_feed.tag_bind(link_tag, "<Leave>", lambda _e: self.txt_feed.configure(cursor=""))
            self.txt_feed.insert(tk.END, "直达 NGA 原楼 >>", link_tag)
            self.txt_feed.insert(tk.END, "\n" + "─" * 76 + "\n", "sep")

            if not is_preview and not (p.category == "闲聊" and mute_chat):
                should_beep = True

        self.txt_feed.see(tk.END)
        self.txt_feed.configure(state=tk.DISABLED)

        if should_beep and self.cfg.get("notify", {}).get("sound_alert", True) and winsound is not None:
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

    def _poll_ui_queue(self) -> None:
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                level, msg = payload
                self.txt_log.configure(state=tk.NORMAL)
                self.txt_log.insert(tk.END, msg + "\n", level if level in ("INFO", "WARNING", "ERROR") else "INFO")
                self.txt_log.see(tk.END)
                self.txt_log.configure(state=tk.DISABLED)
            elif kind == "status":
                text, bg, fg = payload
                if self.is_monitoring:
                    self._set_status(text, bg, fg)
            elif kind == "baseline":
                self._update_baseline_label()
            elif kind == "posts":
                posts, is_preview = payload
                self._append_posts_to_feed(posts, is_preview)
            elif kind == "paused_error":
                self.is_monitoring = False
                self.stop_event.set()
                self.next_check_ts = 0.0
                self.btn_toggle.configure(text="▶ 保存并开始高频监控", bg="#059669", activebackground="#047857")
                self._set_status("▲ 已暂停（请检查Cookie）", "#EA580C", "#FFFFFF")
                self.var_countdown.set("下次检查：已暂停")
                messagebox.showwarning("监控已自动暂停", payload)
            elif kind == "error_dialog":
                title, msg = payload
                messagebox.showerror(title, msg)

        self.root.after(150, self._poll_ui_queue)

    def _tick_countdown(self) -> None:
        if self.is_monitoring and self.next_check_ts > 0:
            rem = max(0, int(self.next_check_ts - time.time()))
            self.var_countdown.set(f"下次检查：{rem} 秒后")
        self.root.after(1000, self._tick_countdown)

    def _on_close(self) -> None:
        if self.is_monitoring:
            self.stop_event.set()
            self.wake_event.set()
        try:
            watcher.save_state(self.state_path, self.state)
        except Exception:
            pass
        self.root.destroy()


def main() -> int:
    enable_windows_dpi_awareness()
    root = tk.Tk()
    NgaWatcherApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
