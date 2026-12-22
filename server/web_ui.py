#!/usr/bin/env python3
"""
NGA -阿狼- 发言高频监控 VPS 轻量网页管理后台（纯 Python 3 标准库，零第三方依赖）。

特性：
1. 适配 Linux VPS（Ubuntu / Debian / CentOS）与 Windows，支持手机/电脑浏览器随时访问；
2. 内置密码登录保护 + HttpOnly Session Cookie + 登录防爆破限速；
3. 支持在网页随时修改 NGA UID / CID、帖子 TID、作者 UID、轮询频率与 6 大手机推送渠道；
4. 支持服务启动后自动开启高频监控（VPS 重启不掉线）、手动立即抓一次、预览最新 3 条、测试推送；
5. 实时发言流（按盘面/闲聊筛选、点击直达原楼）、实时日志查看、一键下载完整 Markdown 存档。
"""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
import hmac
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import threading
import time
from typing import Any
from urllib import parse as urllib_parse

from core import event_bus, sync_schema
from server import security as server_security
import watcher
import sentinel
import screener


class RingLogHandler(logging.Handler):
    """在内存中保留最近 200 条运行日志供 Web 后台实时查询。"""

    def __init__(self, maxlen: int = 200) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._lines: deque[dict[str, str]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self._lock:
                self._lines.append({"level": record.levelname, "text": msg})
        except Exception:
            pass

    def snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._lines)


class MonitorManager:
    """线程安全的监控控制器与内存发言缓存。"""

    def __init__(self, base_dir: Path, config_path: Path) -> None:
        self.base_dir = base_dir
        self.config_path = config_path
        self.state_path = base_dir / "state.json"
        self.logs_dir = base_dir / "logs"

        self.log_buffer = RingLogHandler(maxlen=250)
        self.log_buffer.setFormatter(
            watcher.BeijingFormatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        self.logger = watcher.setup_logging(self.logs_dir / "watcher.log")
        self.logger.addHandler(self.log_buffer)

        self._lock = threading.RLock()
        self.cfg: dict[str, Any] = watcher.load_config(self.config_path)
        self.state: dict[str, Any] = watcher.load_state(self.state_path)

        # 确保存在后台登录密码：优先环境变量 WEB_PASSWORD -> config.json -> 自动生成随机密码并写回
        env_pw = os.environ.get("WEB_PASSWORD", "").strip()
        web_cfg = self.cfg.setdefault("web", {})
        need_cfg_save = False
        if env_pw:
            web_cfg["password"] = env_pw
            need_cfg_save = True
        elif not str(web_cfg.get("password", "")).strip():
            generated = secrets.token_urlsafe(12)
            web_cfg["password"] = generated
            need_cfg_save = True
            # 仅向 stderr 一次性提示随机密码，绝不写入 watcher.log 或网页 RingLogHandler
            print(
                f"[nga-watcher] 检测到未设置 Web 后台密码，已生成随机初始密码并写入 {self.config_path}（权限 600）：{generated}",
                file=sys.stderr,
            )
            self.logger.warning("检测到未设置 Web 后台密码，已自动生成随机密码并写入 config.json（请通过 stderr 或 config.json 查看）。")
        if not str(web_cfg.get("api_token", "")).strip():
            web_cfg["api_token"] = secrets.token_hex(24)
            need_cfg_save = True
        if need_cfg_save:
            watcher.save_config(self.config_path, self.cfg)

        self.recent_posts: deque[dict[str, Any]] = deque(maxlen=100)
        seen_init_pids: set[int] = set()
        dedup_init: list[dict[str, Any]] = []
        for item in watcher.load_recent_posts_jsonl(self.logs_dir / "recent_posts.jsonl", limit=120):
            pid_val = int(item.get("pid") or 0)
            if pid_val > 0:
                if pid_val in seen_init_pids:
                    continue
                seen_init_pids.add(pid_val)
            dedup_init.append(item)
            if len(dedup_init) >= 100:
                break
        for item in reversed(dedup_init):
            self.recent_posts.appendleft(item)
        self.crowd_jsonl_path = self.logs_dir / "crowd_posts.jsonl"
        self.ai_summary_path = self.logs_dir / "latest_ai_summary.json"
        self.sentinel_snapshot_path = self.logs_dir / "sentinel_snapshot.json"
        self.nightly_review_path = self.logs_dir / "latest_nightly_review.json"
        self.screener_path = self.logs_dir / "latest_screener.json"
        self.crowd_posts: list[dict[str, Any]] = watcher.load_recent_posts_jsonl(self.crowd_jsonl_path, limit=120)
        self.crowd_summary: dict[str, Any] = watcher.analyze_crowd_snapshot(
            self.crowd_posts,
            primary_author_id=int(self.cfg.get("author_id", 150058)),
        )
        self.latest_ai_summary: dict[str, Any] = watcher.load_latest_ai_summary(self.ai_summary_path)
        self.sentinel_snapshot: dict[str, Any] = sentinel.load_sentinel_snapshot(self.sentinel_snapshot_path)
        self.latest_nightly_review: dict[str, Any] = sentinel.load_nightly_review(self.nightly_review_path)
        self.latest_screen: dict[str, Any] = screener.load_latest_screen(self.screener_path)
        self.event_bus = event_bus.EventBus(self.logs_dir / "events.jsonl")
        self._event_sink = self._on_watcher_event
        watcher.set_event_sink(self._event_sink)
        self.is_running = False
        self.status_text = "已停止"
        self.status_mode = "stopped"  # stopped | trading | burst | off_hours | paused
        self.last_error = ""
        self.next_check_ts = 0.0

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._bg_jobs = ThreadPoolExecutor(max_workers=2, thread_name_prefix="nga-bg")
        self._nightly_future: Future[Any] | None = None
        self._screener_future: Future[Any] | None = None
        self._ai_summary_lock = threading.Lock()
        self._nightly_lock = threading.Lock()
        self._screener_lock = threading.Lock()

        # Session 与防爆破记录
        self._sessions: dict[str, float] = {}
        self._login_failures: dict[str, list[float]] = {}
        self._global_login_failures: list[float] = []

    def _merge_state_locked(self, domain: str, work_state: dict[str, Any]) -> None:
        """按业务域局部合并 state，彻底杜绝并发接口或后台任务整包覆盖 self.state 造成的丢失更新。"""
        if not isinstance(work_state, dict):
            return
        if domain == "watcher":
            for key in ("last_pid", "baseline_pid", "seen_pids", "post_hashes", "last_checked", "last_new_post_ts", "last_thread_check_ts", "notified_new_tids"):
                if key in work_state:
                    self.state[key] = work_state[key]
        elif domain == "crowd":
            for key in (
                "crowd_last_poll_ts",
                "crowd_pushed_watch_pids",
                "crowd_pushed_hot_pids",
                "crowd_sent_digests",
                "crowd_initialized",
            ):
                if key in work_state:
                    self.state[key] = work_state[key]
        elif domain == "sentinel":
            if isinstance(work_state.get("sentinel"), dict):
                cur_s = self.state.setdefault("sentinel", {})
                if not isinstance(cur_s, dict):
                    cur_s = {}
                    self.state["sentinel"] = cur_s
                for k, v in work_state["sentinel"].items():
                    if k in ("kline_cache", "mkline_cache"):
                        continue
                    cur_s[k] = v
        elif domain == "screener":
            if isinstance(work_state.get("screener"), dict):
                self.state["screener"] = dict(work_state["screener"])

    def get_trusted_proxies(self) -> set[str]:
        with self._lock:
            raw = (self.cfg.get("web") or {}).get("trusted_proxies")
            if isinstance(raw, list) and raw:
                return {str(x).strip() for x in raw if str(x).strip()}
            return {"127.0.0.1", "::1"}

    @property
    def archive_path(self) -> Path:
        return self.logs_dir / f"alang_tid{self.cfg['tid']}.md"

    def get_password(self) -> str:
        with self._lock:
            return str(self.cfg.get("web", {}).get("password", ""))

    def verify_login(self, password: str, client_ip: str) -> tuple[bool, str, str]:
        """校验密码并签发 Session Token，带每 IP + 全局 5 分钟防爆破保护与自动内存裁剪。"""
        now = time.time()
        with self._lock:
            if len(self._login_failures) > 512:
                expired_ips = [ip for ip, arr in self._login_failures.items() if not [t for t in arr if now - t < 300]]
                for ip in expired_ips:
                    self._login_failures.pop(ip, None)
                if len(self._login_failures) > 2000:
                    for ip in list(self._login_failures.keys())[: len(self._login_failures) - 1000]:
                        self._login_failures.pop(ip, None)

            self._global_login_failures = [ts for ts in self._global_login_failures if now - ts < 300]
            if len(self._global_login_failures) >= 60:
                return False, "", "登录尝试过于频繁，请 5 分钟后再试。"

            fails = [ts for ts in self._login_failures.get(client_ip, []) if now - ts < 300]
            if fails:
                self._login_failures[client_ip] = fails
            else:
                self._login_failures.pop(client_ip, None)
            if len(fails) >= 10:
                return False, "", "错误次数过多，请 5 分钟后再试。"

            expected = self.get_password()
            if expected and hmac.compare_digest(password, expected):
                self._login_failures.pop(client_ip, None)
                token = secrets.token_urlsafe(32)
                self._sessions[token] = now + 7 * 86400  # 7 天有效
                self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
                return True, token, "登录成功"

            fails.append(now)
            self._login_failures[client_ip] = fails
            self._global_login_failures.append(now)
            return False, "", "密码错误"

    def rotate_api_token(self) -> str:
        with self._lock:
            new_tok = secrets.token_hex(24)
            self.cfg.setdefault("web", {})["api_token"] = new_tok
            watcher.save_config(self.config_path, self.cfg)
            self.logger.info("已轮换协同 API Token。")
            return new_tok

    def is_session_valid(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        with self._lock:
            exp = self._sessions.get(token, 0.0)
            if exp > now:
                return True
            self._sessions.pop(token, None)
            return False

    def _on_watcher_event(
        self,
        *,
        title: str,
        body: str,
        url: str = "",
        group: str = "",
        level: str = "",
        channels: list[str] | None = None,
        category: str = "",
        symbol: str = "",
        ai_brief: str = "",
    ) -> None:
        self.event_bus.publish(
            title=title,
            body=body,
            url=url,
            group=group,
            level=level,
            channels=channels,
            category=category,
            symbol=symbol,
            ai_brief=ai_brief,
        )

    def get_api_token(self) -> str:
        with self._lock:
            return str((self.cfg.get("web") or {}).get("api_token", "")).strip()

    def is_api_token_valid(self, token: str) -> bool:
        tok = str(token or "").strip()
        if not tok:
            return False
        expected = self.get_api_token()
        return bool(expected) and hmac.compare_digest(tok, expected)

    def revoke_session(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def get_public_status(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            rem = max(0, int(self.next_check_ts - now)) if self.is_running and self.next_check_ts > 0 else None
            return {
                "is_running": self.is_running,
                "status_text": self.status_text,
                "status_mode": self.status_mode,
                "last_error": self.last_error,
                "next_check_sec": rem,
                "last_pid": int(self.state.get("last_pid", 0)),
                "last_checked": str(self.state.get("last_checked", "")),
                "tid": int(self.cfg.get("tid", 47288722)),
                "author_id": int(self.cfg.get("author_id", 150058)),
                "cookie_configured": watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))),
                "recent_count": len(self.recent_posts),
                "server_time": datetime.now(watcher.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            }

    def get_editable_config(self) -> dict[str, Any]:
        with self._lock:
            uid, cid = watcher.extract_uid_cid(str(self.cfg.get("nga_cookie", "")))
            poll = self.cfg.get("polling", {})
            notify = self.cfg.get("notify", {})
            features = self.cfg.get("features", {})
            crowd = self.cfg.get("crowd", {})
            ai_cfg = self.cfg.get("ai", {})
            web_cfg = self.cfg.get("web", {})
            urgent_kws = self.cfg.get("urgent_keywords")
            if urgent_kws is None:
                urgent_kws = list(watcher.DEFAULT_URGENT_KEYWORDS)
            return {
                "nga_uid": uid,
                "nga_cid": cid,
                "tid": int(self.cfg.get("tid", 47288722)),
                "author_id": int(self.cfg.get("author_id", 150058)),
                "mute_chat_push": bool(self.cfg.get("mute_chat_push", True)),
                "urgent_keywords": list(urgent_kws),
                "polling": {
                    "trading_interval_min_sec": int(poll.get("trading_interval_min_sec", 18)),
                    "trading_interval_max_sec": int(poll.get("trading_interval_max_sec", 28)),
                    "burst_duration_sec": int(poll.get("burst_duration_sec", 180)),
                    "burst_interval_min_sec": int(poll.get("burst_interval_min_sec", 10)),
                    "burst_interval_max_sec": int(poll.get("burst_interval_max_sec", 15)),
                    "off_hours_interval_min_sec": int(poll.get("off_hours_interval_min_sec", 300)),
                    "off_hours_interval_max_sec": int(poll.get("off_hours_interval_max_sec", 600)),
                },
                "notify": {
                    "windows_toast": bool(notify.get("windows_toast", False)),
                    "bark_url": str(notify.get("bark_url", "")),
                    "bark_urgent_sound": str(notify.get("bark_urgent_sound", "")),
                    "feishu_webhook": str(notify.get("feishu_webhook", "")),
                    "dingtalk_webhook": str(notify.get("dingtalk_webhook", "")),
                    "wecom_webhook": str(notify.get("wecom_webhook", "")),
                    "pushplus_token": str(notify.get("pushplus_token", "")),
                    "serverchan_sendkey": str(notify.get("serverchan_sendkey", "")),
                },
                "features": {
                    "attach_market_quote": bool(features.get("attach_market_quote", True)),
                    "market_quote_codes": list(features.get("market_quote_codes") or ["sh000688", "sh588170"]),
                    "detect_edits": bool(features.get("detect_edits", True)),
                    "check_new_thread": bool(features.get("check_new_thread", True)),
                    "new_thread_interval_min": int(features.get("new_thread_interval_min", 30)),
                    "batch_merge_threshold": int(features.get("batch_merge_threshold", 3)),
                    "error_alert_threshold": int(features.get("error_alert_threshold", 3)),
                },
                "crowd": {
                    "enabled": bool(crowd.get("enabled", True)),
                    "poll_interval_sec": int(crowd.get("poll_interval_sec", 90)),
                    "fetch_pages": int(crowd.get("fetch_pages", 2)),
                    "watch_authors": [int(x) for x in (crowd.get("watch_authors") or []) if str(x).isdigit()],
                    "watch_author_names": dict(crowd.get("watch_author_names") or {}),
                    "push_watch_authors": bool(crowd.get("push_watch_authors", True)),
                    "high_score_threshold": int(crowd.get("high_score_threshold", 18)),
                    "high_score_min_chars": int(crowd.get("high_score_min_chars", 45)),
                    "high_score_require_market": bool(crowd.get("high_score_require_market", True)),
                    "push_high_score": bool(crowd.get("push_high_score", True)),
                    "digest_enabled": bool(crowd.get("digest_enabled", True)),
                    "digest_times": list(crowd.get("digest_times") or ["09:50", "11:32", "14:10", "15:08"]),
                },
                "ai": {
                    "enabled": bool(ai_cfg.get("enabled", False)),
                    "base_url": str(ai_cfg.get("base_url", "https://api.deepseek.com/v1")),
                    "api_key": str(ai_cfg.get("api_key", "")),
                    "model": str(ai_cfg.get("model", "deepseek-chat")),
                    "timeout_sec": int(ai_cfg.get("timeout_sec", 45)),
                    "use_in_digest": bool(ai_cfg.get("use_in_digest", True)),
                    "custom_prompt": str(ai_cfg.get("custom_prompt", "")),
                },
                "sentinel": self.get_sentinel_config(),
                "web": {
                    "auto_start": bool(web_cfg.get("auto_start", True)),
                },
            }

    def update_config(self, payload: dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            cur_poll = dict(self.cfg.get("polling", {}))
            try:
                tid = int(payload.get("tid", self.cfg["tid"]))
                author_id = int(payload.get("author_id", self.cfg["author_id"]))
                poll_in = payload.get("polling", {})
                t_min = max(10, int(poll_in.get("trading_interval_min_sec", cur_poll.get("trading_interval_min_sec", 18))))
                t_max = max(t_min, int(poll_in.get("trading_interval_max_sec", cur_poll.get("trading_interval_max_sec", 28))))
                b_dur = max(0, int(poll_in.get("burst_duration_sec", cur_poll.get("burst_duration_sec", 180))))
                b_min = max(8, int(poll_in.get("burst_interval_min_sec", cur_poll.get("burst_interval_min_sec", 10))))
                b_max = max(b_min, int(poll_in.get("burst_interval_max_sec", cur_poll.get("burst_interval_max_sec", 15))))
                o_min = max(60, int(poll_in.get("off_hours_interval_min_sec", cur_poll.get("off_hours_interval_min_sec", 300))))
                o_max = max(o_min, int(poll_in.get("off_hours_interval_max_sec", cur_poll.get("off_hours_interval_max_sec", 600))))
            except (TypeError, ValueError):
                return False, "帖子 TID、作者 UID 和轮询间隔必须是正整数。"

            nga_uid = str(payload.get("nga_uid", "")).strip()
            nga_cid = str(payload.get("nga_cid", "")).strip()
            cookie_str = watcher.build_cookie_string(
                nga_uid,
                nga_cid,
                extra_cookie=str(self.cfg.get("nga_cookie", "")),
            )

            self.cfg["tid"] = tid
            self.cfg["author_id"] = author_id
            self.cfg["nga_cookie"] = cookie_str
            self.cfg["mute_chat_push"] = bool(payload.get("mute_chat_push", True))
            if "urgent_keywords" in payload:
                raw_uk = payload["urgent_keywords"]
                if isinstance(raw_uk, str):
                    uk_list = [x.strip() for x in raw_uk.replace("，", ",").split(",") if x.strip()]
                elif isinstance(raw_uk, list):
                    uk_list = [str(x).strip() for x in raw_uk if str(x).strip()]
                else:
                    uk_list = []
                # 去重且保序
                seen_uk: set[str] = set()
                dedup_uk: list[str] = []
                for kw in uk_list:
                    if kw.lower() not in seen_uk:
                        seen_uk.add(kw.lower())
                        dedup_uk.append(kw)
                self.cfg["urgent_keywords"] = dedup_uk or list(watcher.DEFAULT_URGENT_KEYWORDS)
            cur_poll.update(
                {
                    "trading_interval_min_sec": t_min,
                    "trading_interval_max_sec": t_max,
                    "burst_duration_sec": b_dur,
                    "burst_interval_min_sec": b_min,
                    "burst_interval_max_sec": b_max,
                    "off_hours_interval_min_sec": o_min,
                    "off_hours_interval_max_sec": o_max,
                }
            )
            self.cfg["polling"] = cur_poll

            notify_in = payload.get("notify", {})
            if isinstance(notify_in, dict):
                cur_notify = self.cfg.setdefault("notify", {})
                if "windows_toast" in notify_in:
                    cur_notify["windows_toast"] = bool(notify_in["windows_toast"])
                url_checks: dict[str, dict[str, Any]] = {
                    "bark_url": {"allow_http": True, "allow_private": True},
                    "feishu_webhook": {"allowed_hosts": server_security.FEISHU_HOSTS},
                    "dingtalk_webhook": {"allowed_hosts": server_security.DINGTALK_HOSTS},
                    "wecom_webhook": {"allowed_hosts": server_security.WECOM_HOSTS},
                }
                for key in (
                    "bark_url",
                    "bark_urgent_sound",
                    "feishu_webhook",
                    "dingtalk_webhook",
                    "wecom_webhook",
                    "pushplus_token",
                    "serverchan_sendkey",
                ):
                    if key in notify_in:
                        val = str(notify_in[key]).strip()
                        if val and key in url_checks:
                            try:
                                server_security.validate_outbound_url(val, **url_checks[key])
                            except ValueError as exc:
                                return False, f"推送地址 {key} 不合法：{exc}"
                        if val and key == "serverchan_sendkey" and "://" in val:
                            try:
                                server_security.validate_outbound_url(
                                    val,
                                    allowed_hosts=server_security.SERVERCHAN_HOST_SUFFIXES,
                                )
                            except ValueError as exc:
                                return False, f"Server酱地址不合法：{exc}"
                        cur_notify[key] = val

            feat_in = payload.get("features")
            if isinstance(feat_in, dict):
                cur_feat = self.cfg.setdefault("features", {})
                for bkey in ("attach_market_quote", "detect_edits", "check_new_thread"):
                    if bkey in feat_in:
                        cur_feat[bkey] = bool(feat_in[bkey])
                if "market_quote_codes" in feat_in:
                    raw_codes = feat_in["market_quote_codes"]
                    if isinstance(raw_codes, str):
                        raw_list = [c.strip().lower() for c in raw_codes.replace("，", ",").split(",") if c.strip()]
                    elif isinstance(raw_codes, list):
                        raw_list = [str(c).strip().lower() for c in raw_codes if str(c).strip()]
                    else:
                        raw_list = ["sh000688", "sh588170"]
                    codes: list[str] = []
                    for c in raw_list:
                        try:
                            codes.append(server_security.validate_stock_code(c))
                        except ValueError:
                            return False, f"行情标的代码不合法：{c}"
                    cur_feat["market_quote_codes"] = codes or ["sh000688", "sh588170"]
                try:
                    if "new_thread_interval_min" in feat_in:
                        cur_feat["new_thread_interval_min"] = max(10, int(feat_in["new_thread_interval_min"]))
                    if "batch_merge_threshold" in feat_in:
                        cur_feat["batch_merge_threshold"] = max(0, int(feat_in["batch_merge_threshold"]))
                    if "error_alert_threshold" in feat_in:
                        cur_feat["error_alert_threshold"] = max(1, int(feat_in["error_alert_threshold"]))
                except (TypeError, ValueError):
                    return False, "智能告警与合并阈值参数必须是整数。"

            crowd_in = payload.get("crowd")
            if isinstance(crowd_in, dict):
                cur_crowd = self.cfg.setdefault("crowd", {})
                for bkey in ("enabled", "push_watch_authors", "push_high_score", "high_score_require_market", "digest_enabled"):
                    if bkey in crowd_in:
                        cur_crowd[bkey] = bool(crowd_in[bkey])
                try:
                    if "poll_interval_sec" in crowd_in:
                        cur_crowd["poll_interval_sec"] = max(30, int(crowd_in["poll_interval_sec"]))
                    if "fetch_pages" in crowd_in:
                        cur_crowd["fetch_pages"] = max(1, min(3, int(crowd_in["fetch_pages"])))
                    if "high_score_threshold" in crowd_in:
                        cur_crowd["high_score_threshold"] = max(2, int(crowd_in["high_score_threshold"]))
                    if "high_score_min_chars" in crowd_in:
                        cur_crowd["high_score_min_chars"] = max(0, int(crowd_in["high_score_min_chars"]))
                except (TypeError, ValueError):
                    return False, "全楼观察轮询间隔、拉取页数、高赞阈值和最小字数必须是整数。"
                if "watch_authors" in crowd_in:
                    raw_wa = crowd_in["watch_authors"]
                    if isinstance(raw_wa, str):
                        wa_list = [int(x.strip()) for x in raw_wa.replace("，", ",").split(",") if x.strip().isdigit()]
                    elif isinstance(raw_wa, list):
                        wa_list = [int(x) for x in raw_wa if str(x).strip().isdigit()]
                    else:
                        wa_list = []
                    cur_crowd["watch_authors"] = sorted(set(wa_list))
                if "digest_times" in crowd_in:
                    raw_dt = crowd_in["digest_times"]
                    if isinstance(raw_dt, str):
                        dt_list = [x.strip() for x in raw_dt.replace("，", ",").split(",") if x.strip()]
                    elif isinstance(raw_dt, list):
                        dt_list = [str(x).strip() for x in raw_dt if str(x).strip()]
                    else:
                        dt_list = ["09:50", "11:32", "14:10", "15:08"]
                    cur_crowd["digest_times"] = dt_list

            sent_in = payload.get("sentinel")
            if isinstance(sent_in, dict):
                before_dig = sync_schema.canonical_digest(sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config()))
                ok_s, err_s = self._apply_sentinel_fields(sent_in)
                if not ok_s:
                    return False, err_s
                after_dig = sync_schema.canonical_digest(sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config()))
                if after_dig != before_dig:
                    s_cur = self.cfg.setdefault("sentinel", sentinel.default_sentinel_config())
                    s_cur["sync_revision"] = max(0, int(s_cur.get("sync_revision", 0) or 0)) + 1
                    s_cur["sync_updated_at"] = datetime.now(watcher.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
                    s_cur["sync_source"] = "web"

            ai_in = payload.get("ai")
            if isinstance(ai_in, dict):
                cur_ai = self.cfg.setdefault("ai", {})
                old_base_url = str(cur_ai.get("base_url", "")).strip().rstrip("/")
                old_api_key = str(cur_ai.get("api_key", "")).strip()
                if "base_url" in ai_in:
                    new_base_url = str(ai_in["base_url"]).strip()
                    if new_base_url:
                        try:
                            server_security.validate_outbound_url(new_base_url, allow_http=True, allow_private=True)
                        except ValueError as exc:
                            return False, f"AI Base URL 不合法：{exc}"
                for bkey in ("enabled", "use_in_digest"):
                    if bkey in ai_in:
                        cur_ai[bkey] = bool(ai_in[bkey])
                for skey in ("base_url", "api_key", "model", "custom_prompt"):
                    if skey in ai_in:
                        cur_ai[skey] = str(ai_in[skey]).strip()
                # 防 API Key 劫持外泄：修改 base_url 且未同时传入新 api_key 时清空原 api_key
                new_base_norm = str(cur_ai.get("base_url", "")).strip().rstrip("/")
                incoming_key = str(ai_in.get("api_key", "")).strip() if "api_key" in ai_in else ""
                if old_base_url and new_base_norm and new_base_norm != old_base_url:
                    if not incoming_key or incoming_key == old_api_key:
                        cur_ai["api_key"] = ""
                if "timeout_sec" in ai_in:
                    try:
                        cur_ai["timeout_sec"] = max(5, int(ai_in["timeout_sec"]))
                    except (TypeError, ValueError):
                        return False, "AI 超时时间必须是整数。"

            web_in = payload.get("web", {})
            if isinstance(web_in, dict):
                cur_web = self.cfg.setdefault("web", {})
                if "auto_start" in web_in:
                    cur_web["auto_start"] = bool(web_in["auto_start"])
                new_pw = str(web_in.get("new_password", "")).strip()
                if new_pw:
                    if len(new_pw) < 6:
                        return False, "新后台密码至少需要 6 位。"
                    cur_web["password"] = new_pw
                    # 修改密码后立即失效全部旧会话并轮换 api_token
                    self._sessions.clear()
                    cur_web["api_token"] = secrets.token_hex(24)

            watcher.save_config(self.config_path, self.cfg)
            self.logger.info("已通过 Web 后台更新配置（tid=%s, author_id=%s）。", tid, author_id)
            return True, "配置已保存"

    def _record_posts(self, posts: list[watcher.NgaPost], is_preview: bool = False) -> None:
        with self._lock:
            for p in posts:
                if not is_preview and p.pid > 0:
                    # 原楼编辑或重复入队时按 pid 覆盖旧记录，保持最新内容置顶且不出现重复楼层
                    kept = [
                        item for item in self.recent_posts
                        if not (int(item.get("pid") or 0) == p.pid and not item.get("is_preview", False))
                    ]
                    self.recent_posts = deque(kept, maxlen=self.recent_posts.maxlen)
                else:
                    if any(
                        int(item.get("pid") or 0) == p.pid
                        and bool(item.get("is_preview", False)) == is_preview
                        and bool(item.get("is_edited", False)) == p.is_edited
                        and str(item.get("body_text") or "") == p.body_text
                        for item in self.recent_posts
                    ):
                        continue
                item = asdict(p)
                item["is_preview"] = is_preview
                self.recent_posts.appendleft(item)

    def start(self) -> tuple[bool, str]:
        prev_thread: threading.Thread | None = None
        with self._lock:
            if self.is_running:
                return True, "监控已在运行中"
            if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
                return False, "尚未填写有效的 NGA UID 和 CID，请先在“账号配置”页保存。"
            prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive() and prev_thread is not threading.current_thread():
            self._stop_event.set()
            self._wake_event.set()
            prev_thread.join(timeout=5.0)
        with self._lock:
            if self.is_running:
                return True, "监控已在运行中"
            if self._thread is not None and self._thread.is_alive():
                return False, "上一监控线程正在收尾退出，请稍后再点启动。"
            self._stop_event.clear()
            self._wake_event.clear()
            self.is_running = True
            self.last_error = ""
            self.status_text = "正在启动..."
            self.status_mode = "trading"
            self._thread = threading.Thread(target=self._loop, daemon=True, name="nga-main-loop")
            self._thread.start()
            return True, "高频监控已启动"

    def stop(self) -> tuple[bool, str]:
        thread_to_join: threading.Thread | None = None
        with self._lock:
            self.is_running = False
            self._stop_event.set()
            self._wake_event.set()
            self.next_check_ts = 0.0
            self.status_text = "已停止"
            self.status_mode = "stopped"
            thread_to_join = self._thread
            watcher.save_state(self.state_path, self.state)
            self.logger.info("监控已停止。")
        if thread_to_join is not None and thread_to_join.is_alive() and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=3.0)
        return True, "监控已停止"

    def close(self) -> None:
        """停止监控、回收后台线程池并关闭日志文件句柄，确保进程优雅退出。"""
        with watcher._EVENT_SINK_LOCK:
            if watcher._EVENT_SINK is self._event_sink:
                watcher._EVENT_SINK = None
        self.stop()
        try:
            self._bg_jobs.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        for handler in list(self.logger.handlers):
            try:
                handler.close()
            except Exception:
                pass
            self.logger.removeHandler(handler)

    def trigger_check_now(self) -> tuple[bool, str, list[dict[str, Any]]]:
        with self._lock:
            if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
                return False, "请先配置有效的 NGA UID 和 CID。", []
            if self.is_running:
                self.logger.info("收到 Web 指令：立即触发一次检查...")
                self._wake_event.set()
                return True, "已触发后台立即检查，请稍候 2 秒刷新状态。", []
            cfg_snap = json.loads(json.dumps(self.cfg))
            state_work = json.loads(json.dumps(self.state))
            archive_path = self.archive_path

        # 未开启守护循环时在锁外执行网络检查，完成后局部合并状态
        try:
            new_posts = watcher.check_once(cfg_snap, state_work, archive_path, self.logger)
            with self._lock:
                self._merge_state_locked("watcher", state_work)
                watcher.save_state(self.state_path, self.state)
            if new_posts:
                self._record_posts(new_posts, is_preview=False)
                return True, f"捕获 {len(new_posts)} 条新发言！", [asdict(p) for p in new_posts]
            return True, "检查完成，暂无新发言。", []
        except Exception as exc:
            self.logger.error("单次检查失败：%s", exc)
            return False, str(exc), []

    def fetch_latest_preview(self) -> tuple[bool, str, list[dict[str, Any]]]:
        with self._lock:
            if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
                return False, "请先配置有效的 NGA UID 和 CID。", []
            tid = int(self.cfg["tid"])
            author_id = int(self.cfg["author_id"])
            cookie = str(self.cfg.get("nga_cookie", ""))

        try:
            res = watcher.fetch_nga_page(tid=tid, author_id=author_id, page="e", cookie=cookie)
            latest = res.posts[-5:]
            self._record_posts(latest, is_preview=True)
            self.logger.info("预览拉取成功：《%s》第 %d 页，最新 %d 条。", res.thread_title, res.current_page, len(latest))
            return True, f"拉取成功（第 {res.current_page} 页）", [asdict(p) for p in reversed(latest)]
        except Exception as exc:
            self.logger.error("预览拉取失败：%s", exc)
            return False, str(exc), []

    def test_notify(self) -> tuple[bool, str]:
        with self._lock:
            tid = int(self.cfg["tid"])
            author_id = int(self.cfg["author_id"])
            notify_cfg = dict(self.cfg.get("notify", {}))
        title = "[测试] NGA 阿狼监控通知已连通"
        body = (
            "如果你在手机上看到了这条消息，说明 VPS 推送配置成功！\n"
            f"监控帖子：tid={tid} | 作者 UID={author_id}\n"
            f"测试时间：{datetime.now(watcher.BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}"
        )
        url = f"https://bbs.nga.cn/read.php?tid={tid}&authorid={author_id}"
        channels = watcher.send_notifications(title, body, url, notify_cfg, self.logger)
        if not channels:
            return False, "未启用任何手机推送渠道，请先在“手机推送”页填写 Bark/飞书/钉钉/企微/PushPlus/Server酱 并保存。"
        return True, f"已向以下渠道发送测试消息：{', '.join(channels)}"

    def get_crowd_payload(self) -> dict[str, Any]:
        with self._lock:
            crowd_cfg = self.cfg.get("crowd") or {}
            ai_cfg = self.cfg.get("ai") or {}
            watch_list = [int(x) for x in (crowd_cfg.get("watch_authors") or []) if str(x).isdigit()]
            watch_set = set(watch_list)
            primary_id = int(self.cfg.get("author_id", 150058))
            posts_out: list[dict[str, Any]] = []
            for item in self.crowd_posts:
                copied = dict(item)
                aid = int(copied.get("author_id") or 0)
                copied["role"] = "primary" if aid == primary_id else ("watch" if aid in watch_set else "crowd")
                posts_out.append(copied)
            return {
                "posts": posts_out,
                "summary": dict(self.crowd_summary),
                "watch_authors": watch_list,
                "watch_author_names": dict(crowd_cfg.get("watch_author_names") or {}),
                "high_score_threshold": int(crowd_cfg.get("high_score_threshold", 18)),
                "primary_author_id": primary_id,
                "enabled": bool(crowd_cfg.get("enabled", True)),
                "ai_enabled": bool(ai_cfg.get("enabled") and str(ai_cfg.get("api_key", "")).strip()),
                "ai_summary": dict(self.latest_ai_summary),
            }

    def run_ai_crowd_summary(self, push: bool = False) -> tuple[bool, str, dict[str, Any]]:
        if not self._ai_summary_lock.acquire(blocking=False):
            return False, "已有 AI 全楼解读正在生成中，请稍候片刻。", {}
        try:
            with self._lock:
                cfg_snap = json.loads(json.dumps(self.cfg))
                ai_cfg = cfg_snap.get("ai") or {}
                if not str(ai_cfg.get("api_key", "")).strip():
                    return False, "请先在「账号与监控策略 → AI 情绪与干货总结」填入 API Key 并保存。", {}
                crowd_snap = list(self.crowd_posts)
                primary_snap = list(self.recent_posts)
                sentinel_snap = dict(self.sentinel_snapshot)

            if not crowd_snap and watcher.is_cookie_configured(str(cfg_snap.get("nga_cookie", ""))):
                ok_rf, _, _ = self.refresh_crowd_now()
                if ok_rf:
                    with self._lock:
                        crowd_snap = list(self.crowd_posts)

            if not crowd_snap:
                return False, "暂无全楼发言缓存，请先点“立即刷新全楼”。", {}

            if not sentinel_snap:
                try:
                    ok_sn, _, sn_payload = self.refresh_sentinel_now()
                    if ok_sn:
                        sentinel_snap = dict(sn_payload.get("snapshot") or {})
                except Exception:
                    sentinel_snap = {}
            sentinel_ctx = sentinel.format_sentinel_context_for_ai(sentinel_snap)

            features = cfg_snap.get("features") or {}
            mkt = ""
            if features.get("attach_market_quote", True):
                mkt = watcher.fetch_market_snapshot(list(features.get("market_quote_codes") or ["sh000688", "sh588170"]), timeout=2.0)

            ai_res = watcher.generate_ai_crowd_digest(
                cfg_snap,
                crowd_posts=crowd_snap,
                primary_posts=primary_snap,
                logger=self.logger,
                market_snapshot=mkt,
                slot_label="手动解读",
                force=True,
                sentinel_context=sentinel_ctx,
            )
            if ai_res is None:
                return False, "AI 接口调用失败，请检查 Base URL / API Key / 模型名（详见运行日志）。", {}

            watcher.save_latest_ai_summary(self.ai_summary_path, ai_res)
            with self._lock:
                self.latest_ai_summary = ai_res

            msg = f"AI 全楼解读已生成（{ai_res['model']}）"
            if push:
                tid = int(cfg_snap["tid"])
                url = f"https://bbs.nga.cn/read.php?tid={tid}&page=e"
                title = f"[AI全楼解读] {ai_res['sample_count']}条楼友讨论 ({ai_res['generated_at'][11:16]})"
                body_lines = []
                if mkt:
                    body_lines.append(f"盘面：{mkt}\n")
                body_lines.append(ai_res["content"])
                body_lines.append(f"\n模型：{ai_res['model']} | 直达末页：{url}")
                channels = watcher.send_notifications(title, "\n".join(body_lines), url, cfg_snap.get("notify", {}), self.logger, group="NGA-Crowd")
                msg += f"，已推至：{', '.join(channels) if channels else '无通知渠道'}"

            return True, msg, self.get_crowd_payload()
        finally:
            self._ai_summary_lock.release()

    def refresh_crowd_now(self) -> tuple[bool, str, dict[str, Any]]:
        with self._lock:
            if not watcher.is_cookie_configured(str(self.cfg.get("nga_cookie", ""))):
                return False, "请先配置有效的 NGA UID 和 CID。", {}
            cfg_snap = json.loads(json.dumps(self.cfg))
            state_work = json.loads(json.dumps(self.state))
        try:
            posts, summary = watcher.check_crowd_once(
                cfg_snap,
                state_work,
                self.crowd_jsonl_path,
                self.logger,
                force=True,
            )
            with self._lock:
                self._merge_state_locked("crowd", state_work)
                watcher.save_state(self.state_path, self.state)
                self.crowd_posts = posts
                self.crowd_summary = summary
            return True, f"全楼已刷新（当前缓存 {len(posts)} 条）", self.get_crowd_payload()
        except Exception as exc:
            self.logger.warning("手动刷新全楼失败：%s", exc)
            return False, str(exc), {}

    def toggle_watch_author(self, author_id_raw: Any, author_name: str = "") -> tuple[bool, str, dict[str, Any]]:
        try:
            aid = int(author_id_raw)
            if aid <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return False, "作者 UID 无效。", {}
        with self._lock:
            if aid == int(self.cfg.get("author_id", 150058)):
                return False, "该作者已是主关注作者，无需加入副观察名单。", self.get_crowd_payload()
            crowd_cfg = self.cfg.setdefault("crowd", {})
            cur_list = [int(x) for x in (crowd_cfg.get("watch_authors") or []) if str(x).isdigit()]
            names_map = dict(crowd_cfg.get("watch_author_names") or {})
            if aid in cur_list:
                cur_list = [x for x in cur_list if x != aid]
                msg = f"已将 {author_name or ('UID ' + str(aid))} 移出副观察名单"
            else:
                cur_list.append(aid)
                if author_name.strip():
                    names_map[str(aid)] = author_name.strip()
                msg = f"已将 {author_name or ('UID ' + str(aid))} 加入副观察名单"
            crowd_cfg["watch_authors"] = sorted(set(cur_list))
            crowd_cfg["watch_author_names"] = names_map
            watcher.save_config(self.config_path, self.cfg)
            self.logger.info(msg)
        return True, msg, self.get_crowd_payload()

    def get_sentinel_config(self) -> dict[str, Any]:
        with self._lock:
            merged = sentinel.default_sentinel_config()
            raw = self.cfg.get("sentinel")
            if isinstance(raw, dict):
                merged.update(raw)
            return merged

    def get_screener_config(self) -> dict[str, Any]:
        with self._lock:
            merged = screener.default_screener_config()
            raw = self.cfg.get("screener")
            if isinstance(raw, dict):
                merged.update(raw)
            return merged

    def get_sentinel_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "config": self.get_sentinel_config(),
                "snapshot": dict(self.sentinel_snapshot),
                "ai_summary": dict(self.latest_ai_summary),
                "nightly_review": dict(self.latest_nightly_review),
                "screener": dict(self.latest_screen),
                "screener_config": self.get_screener_config(),
            }

    def _apply_sentinel_fields(self, sent_in: dict[str, Any]) -> tuple[bool, str]:
        cur = self.cfg.setdefault("sentinel", sentinel.default_sentinel_config())
        for bkey in (
            "enabled",
            "enable_volume_fade",
            "enable_ma55_alerts",
            "enable_dive_warning",
            "enable_ai_alert_brief",
            "enable_market_volume_alert",
            "enable_t_window_alerts",
            "enable_profit_guard_alert",
            "push_alerts",
            "nightly_review_enabled",
            "nightly_review_push",
        ):
            if bkey in sent_in:
                cur[bkey] = bool(sent_in[bkey])
        for skey in ("symbol", "symbol_name", "index_code", "gauge_code", "gauge_name"):
            if skey in sent_in:
                val = str(sent_in[skey]).strip()
                if val:
                    if skey.endswith("_code") or skey == "symbol":
                        try:
                            cur[skey] = server_security.validate_stock_code(val)
                        except ValueError:
                            return False, f"标的代码 {skey} 不合法：{val}"
                    else:
                        cur[skey] = val
        if "nightly_review_time" in sent_in:
            raw_t = str(sent_in["nightly_review_time"] or "").strip()
            m_t = re.match(r"^(\d{1,2}):(\d{2})$", raw_t)
            if not m_t or int(m_t.group(1)) > 23 or int(m_t.group(2)) > 59:
                return False, "晚间复盘时间格式需为 HH:MM（如 20:30）。"
            cur["nightly_review_time"] = f"{int(m_t.group(1)):02d}:{int(m_t.group(2)):02d}"
        sc_cur = self.cfg.setdefault("screener", screener.default_screener_config())
        if "screener_enabled" in sent_in:
            sc_cur["enabled"] = bool(sent_in["screener_enabled"])
        if "screener_push" in sent_in:
            sc_cur["push"] = bool(sent_in["screener_push"])
        if "screener_time" in sent_in:
            raw_st = str(sent_in["screener_time"] or "").strip()
            m_st = re.match(r"^(\d{1,2}):(\d{2})$", raw_st)
            if not m_st or int(m_st.group(1)) > 23 or int(m_st.group(2)) > 59:
                return False, "双跌停筛选时间格式需为 HH:MM（如 20:05）。"
            sc_cur["run_time"] = f"{int(m_st.group(1)):02d}:{int(m_st.group(2)):02d}"
        if "nightly_review_model" in sent_in:
            cur["nightly_review_model"] = str(sent_in["nightly_review_model"] or "").strip()[:80]
        if "core_premises" in sent_in:
            cur["core_premises"] = str(sent_in["core_premises"] or "").strip()[:2000]
        if "extra_holdings" in sent_in:
            cur["extra_holdings"] = sentinel.parse_extra_holdings(sent_in["extra_holdings"])
        if "weight_codes" in sent_in:
            raw_wc = sent_in["weight_codes"]
            if isinstance(raw_wc, str):
                wc_list = [x.strip().lower() for x in raw_wc.replace("，", ",").split(",") if x.strip()]
            elif isinstance(raw_wc, list):
                wc_list = [str(x).strip().lower() for x in raw_wc if str(x).strip()]
            else:
                wc_list = []
            norm_wc: list[str] = []
            for wc in wc_list:
                try:
                    norm_wc.append(server_security.validate_stock_code(wc))
                except ValueError:
                    return False, f"权重股代码不合法：{wc}"
            cur["weight_codes"] = norm_wc
        try:
            if "poll_interval_sec" in sent_in:
                cur["poll_interval_sec"] = max(20, int(sent_in["poll_interval_sec"]))
            if "nightly_review_days" in sent_in:
                cur["nightly_review_days"] = max(1, min(14, int(float(sent_in["nightly_review_days"]))))
            if "position_shares" in sent_in:
                cur["position_shares"] = max(0, int(float(sent_in["position_shares"])))
            for fkey, lo in (
                ("cost_price", 0.0),
                ("cash_available", 0.0),
                ("box_low", 0.0),
                ("box_high", 0.0),
                ("stop_loss", 0.0),
                ("b_confirm_level", 0.0),
                ("index_support", 0.0),
                ("gauge_shrink_yi", 0.0),
                ("gauge_pullback_pct", 0.0),
                ("surge_pct_5m", 0.0),
            ):
                if fkey in sent_in:
                    cur[fkey] = round(max(lo, float(sent_in[fkey])), 4)
        except (TypeError, ValueError):
            return False, "哨兵参数（持仓份数、价格、阈值、回溯天数、轮询秒数）必须是有效数字。"

        # 若网页端更新了 box_low / box_high，同步对齐主标的 alerts 里的上下沿，防止旧预警在同步时反写覆盖
        if "box_low" in sent_in or "box_high" in sent_in:
            prim = str(cur.get("symbol") or "sh588170").strip().lower()
            alerts = cur.get("alerts")
            if isinstance(alerts, list):
                for a in alerts:
                    if isinstance(a, dict) and str(a.get("code") or "").strip().lower() == prim:
                        if "box_high" in sent_in:
                            a["high_price"] = cur["box_high"] if cur["box_high"] > 0 else None
                        if "box_low" in sent_in:
                            a["low_price"] = cur["box_low"] if cur["box_low"] > 0 else None
        return True, ""

    def _refresh_snapshot_positions_locked(self) -> None:
        s_cfg = self.get_sentinel_config()
        if not self.sentinel_snapshot:
            return
        snap = dict(self.sentinel_snapshot)
        sym_p = float((snap.get("symbol") or {}).get("price") or 0)
        shares = int(s_cfg.get("position_shares", 0) or 0)
        cost_p = float(s_cfg.get("cost_price", 0) or 0)
        cash = float(s_cfg.get("cash_available", 0) or 0)
        mkt_val = round(shares * sym_p, 2)
        pnl = round((sym_p - cost_p) * shares, 2) if (shares > 0 and cost_p > 0 and sym_p > 0) else 0.0
        pnl_pct = round(((sym_p - cost_p) / cost_p * 100.0) if (cost_p > 0 and sym_p > 0) else 0.0, 2)

        old_extra_map = {
            str(item.get("code") or ""): item
            for item in (snap.get("extra_holdings") or [])
            if isinstance(item, dict)
        }
        extra_out: list[dict[str, Any]] = []
        extra_mkt = 0.0
        extra_pnl = 0.0
        sym_code = str(s_cfg.get("symbol") or "").strip().lower()
        for eh in sentinel.parse_extra_holdings(s_cfg.get("extra_holdings")):
            ec = eh["code"]
            if ec == sym_code:
                continue
            prev_item = dict(old_extra_map.get(ec) or {})
            ep = float(prev_item.get("price") or 0)
            es = int(eh["shares"])
            ecost = float(eh["cost_price"])
            emv = round(es * ep, 2) if ep > 0 else round(es * ecost, 2)
            epnl = round((ep - ecost) * es, 2) if (ep > 0 and ecost > 0 and es > 0) else 0.0
            epnl_pct = round(((ep - ecost) / ecost * 100.0) if (ep > 0 and ecost > 0) else 0.0, 2)
            extra_mkt += emv
            extra_pnl += epnl
            extra_out.append({
                "code": ec,
                "short_code": prev_item.get("short_code") or ec[-6:],
                "name": prev_item.get("name") or eh["name"],
                "shares": es,
                "cost_price": round(ecost, 4),
                "price": ep,
                "prev_close": float(prev_item.get("prev_close") or 0),
                "open": float(prev_item.get("open") or 0),
                "high": float(prev_item.get("high") or 0),
                "low": float(prev_item.get("low") or 0),
                "chg_pct": float(prev_item.get("chg_pct") or 0),
                "amount_yi": float(prev_item.get("amount_yi") or 0),
                "est_amount_yi": float(prev_item.get("est_amount_yi") or 0),
                "market_value": round(emv, 2),
                "pnl": epnl,
                "pnl_pct": epnl_pct,
            })

        extra_mkt = round(extra_mkt, 2)
        extra_pnl = round(extra_pnl, 2)
        total_mkt = round(mkt_val + extra_mkt, 2)
        total_a = round(total_mkt + cash, 2)
        total_pnl = round(pnl + extra_pnl, 2)
        snap["extra_holdings"] = extra_out
        snap["position"] = {
            "shares": shares,
            "cost_price": round(cost_p, 4),
            "cash": round(cash, 2),
            "market_value": mkt_val,
            "extra_market_value": extra_mkt,
            "extra_pnl": extra_pnl,
            "total_market_value": total_mkt,
            "total_assets": total_a,
            "pnl": pnl,
            "total_pnl": total_pnl,
            "pnl_pct": pnl_pct,
            "pos_pct": round((total_mkt / total_a * 100.0) if total_a > 0 else 0.0, 1),
        }
        snap["targets"] = {
            "box_low": float(s_cfg.get("box_low", 0.766)),
            "box_high": float(s_cfg.get("box_high", 0.831)),
            "stop_loss": float(s_cfg.get("stop_loss", 0.753)),
            "b_confirm_level": float(s_cfg.get("b_confirm_level", 3700.0)),
            "index_support": float(s_cfg.get("index_support", 3600.0)),
            "gauge_shrink_yi": float(s_cfg.get("gauge_shrink_yi", 135.0)),
            "gauge_pullback_pct": float(s_cfg.get("gauge_pullback_pct", 3.0)),
            "core_premises": str(s_cfg.get("core_premises", "") or "").strip(),
        }
        self.sentinel_snapshot = snap
        sentinel.save_sentinel_snapshot(self.sentinel_snapshot_path, snap)

    def get_sync_state(self) -> dict[str, Any]:
        with self._lock:
            s_cfg = self.get_sentinel_config()
            return sync_schema.sentinel_cfg_to_sync_state(s_cfg)

    def apply_sync_state(self, payload: dict[str, Any]) -> tuple[int, str, dict[str, Any]]:
        if not isinstance(payload, dict):
            return 400, "无效的同步请求体。", {"ok": False}
        raw_state = payload.get("state") if isinstance(payload.get("state"), dict) else payload
        incoming = sync_schema.normalize_sync_state(raw_state)
        try:
            base_rev = max(0, int(payload.get("base_revision") or 0))
        except (TypeError, ValueError):
            base_rev = 0
        force = bool(payload.get("force", False))
        source = str(payload.get("source") or incoming.get("source") or "desktop").strip() or "desktop"

        with self._lock:
            cur_s = self.cfg.setdefault("sentinel", sentinel.default_sentinel_config())
            cur_state = sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config())
            cur_rev = int(cur_state.get("revision") or 0)
            same_digest = sync_schema.canonical_digest(cur_state) == sync_schema.canonical_digest(incoming)

            if base_rev < cur_rev and not force and not same_digest:
                return (
                    409,
                    f"云端版本已更新（桌面基于 v{base_rev}，云端已到 v{cur_rev}）",
                    {"ok": False, "conflict": True, "revision": cur_rev, "state": cur_state},
                )

            if same_digest and cur_rev > 0:
                return 200, "双端账本已一致", {"ok": True, "revision": cur_rev, "state": cur_state}

            updated_s = sync_schema.apply_sync_state_to_sentinel_cfg(cur_s, incoming)
            new_rev = cur_rev + 1
            now_str = datetime.now(watcher.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
            updated_s["sync_revision"] = new_rev
            updated_s["sync_updated_at"] = now_str
            updated_s["sync_source"] = source
            self.cfg["sentinel"] = updated_s
            watcher.save_config(self.config_path, self.cfg)
            self._refresh_snapshot_positions_locked()
            out_state = sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config())
            self.logger.info(
                "已同步桌面端持仓配置（v%d，来源 %s，持仓 %d 只）。",
                new_rev,
                source,
                len(out_state.get("holdings") or []),
            )
            return 200, f"双向同步成功 (v{new_rev})", {"ok": True, "revision": new_rev, "state": out_state}

    def _build_sync_brief_locked(self) -> dict[str, Any]:
        s_cfg = self.get_sentinel_config()
        snap = self.sentinel_snapshot or {}
        sym = snap.get("symbol") or {}
        idx = snap.get("index") or {}
        mv = snap.get("market_volume") or {}
        scr = self.latest_screen or {}
        sent = scr.get("sentiment") or snap.get("sentiment") or {}

        price = float(sym.get("price") or 0)
        chg = float(sym.get("chg_pct") or 0)
        stop = float(s_cfg.get("stop_loss", 0.753) or 0)
        box_low = float(s_cfg.get("box_low", 0.766) or 0)
        box_high = float(s_cfg.get("box_high", 0.831) or 0)

        reg = snap.get("regime") or {}
        t_sig = snap.get("intraday_t") or {}
        swp = snap.get("swing_protection") or {}
        ma55_sym = ((snap.get("ma55") or {}).get("symbol") or {}) if isinstance(snap.get("ma55"), dict) else {}

        light = "neutral"
        sig_text = "箱体观察"
        if price > 0:
            if stop > 0 and price <= stop:
                light, sig_text = "danger", f"破防守 {stop:.3f}"
            elif str(reg.get("effective_state") or "") == "RISK":
                light, sig_text = "danger", f"RISK·{reg.get('break_kind') or '控仓≤30%'}"
            elif box_high > 0 and price >= box_high * 0.996:
                light, sig_text = "caution", f"近高抛 {box_high:.3f}"
            elif box_low > 0 and price <= box_low * 1.004:
                light, sig_text = "bull", f"近低吸 {box_low:.3f}"
            elif chg >= 1.5:
                light, sig_text = "bull", "偏强运行"

        latest_alang_post: dict[str, Any] | None = None
        if self.recent_posts:
            lp = self.recent_posts[0]
            raw_body = str(lp.get("body_text") or "").strip()
            preview_line = " ".join(raw_body.split())[:140]
            latest_alang_post = {
                "pid": int(lp.get("pid") or 0),
                "lou": int(lp.get("lou") or 0),
                "post_date": str(lp.get("post_date") or ""),
                "category": str(lp.get("category") or "盘面"),
                "is_edited": bool(lp.get("is_edited", False)),
                "quote_author": str(lp.get("quote_author") or ""),
                "quote_text": str(lp.get("quote_text") or "")[:100],
                "preview": preview_line,
                "body_text": raw_body[:450],
                "url": str(lp.get("url") or ""),
            }

        return {
            "symbol_code": str(s_cfg.get("symbol") or "sh588170"),
            "symbol_name": str(sym.get("name") or s_cfg.get("symbol_name") or "588170"),
            "symbol_price": price,
            "symbol_chg": chg,
            "index_price": float(idx.get("price") or 0),
            "index_chg": float(idx.get("chg_pct") or 0),
            "box_low": box_low,
            "box_high": box_high,
            "stop_loss": stop,
            "signal_light": light,
            "signal_text": sig_text,
            "market_volume": mv,
            "sentiment": sent,
            "regime": reg,
            "intraday_t": t_sig,
            "swing_protection": swp,
            "ma55_symbol": ma55_sym,
            "latest_alang_post": latest_alang_post,
            "crowd_count": len(self.crowd_posts),
            "snapshot_at": str(snap.get("updated_at") or ""),
        }

    def get_sync_poll(self, since_id: int = 0, state_rev: int = 0, limit: int = 50) -> dict[str, Any]:
        events = self.event_bus.since(since_id=since_id, limit=limit)
        latest_id = self.event_bus.latest_id()
        with self._lock:
            cur_state = sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config())
            cur_rev = int(cur_state.get("revision") or 0)
            brief = self._build_sync_brief_locked()
            server_time = datetime.now(watcher.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "ok": True,
            "server_time": server_time,
            "latest_event_id": latest_id,
            "events": events,
            "state_revision": cur_rev,
            "state": cur_state if (state_rev <= 0 or cur_rev > state_rev) else None,
            "brief": brief,
        }

    def get_sync_hub(self) -> dict[str, Any]:
        events = self.event_bus.recent(limit=40)
        with self._lock:
            brief = self._build_sync_brief_locked()
            s_cfg = self.get_sentinel_config()
            posts = [dict(p) for p in self.recent_posts][:25]
            crowd_cfg = self.cfg.get("crowd") or {}
            watch_set = {int(x) for x in (crowd_cfg.get("watch_authors") or []) if str(x).isdigit()}
            primary_id = int(self.cfg.get("author_id", 150058))
            crowd_out: list[dict[str, Any]] = []
            for item in self.crowd_posts[:45]:
                copied = dict(item)
                aid = int(copied.get("author_id") or 0)
                copied["role"] = "primary" if aid == primary_id else ("watch" if aid in watch_set else "crowd")
                crowd_out.append(copied)
            crowd_summary = dict(self.crowd_summary)
            crowd_ai_summary = dict(self.latest_ai_summary)
            scr = dict(self.latest_screen)
            nightly = dict(self.latest_nightly_review)
            cur_rev = int(s_cfg.get("sync_revision", 0) or 0)
        return {
            "ok": True,
            "state_revision": cur_rev,
            "brief": brief,
            "events": events,
            "alang_posts": posts,
            "crowd_posts": crowd_out,
            "crowd_summary": crowd_summary,
            "crowd_ai_summary": crowd_ai_summary,
            "screener": scr,
            "nightly_review": nightly,
            "sentinel_config": {
                "symbol": s_cfg.get("symbol"),
                "symbol_name": s_cfg.get("symbol_name"),
                "box_low": s_cfg.get("box_low"),
                "box_high": s_cfg.get("box_high"),
                "stop_loss": s_cfg.get("stop_loss"),
                "b_confirm_level": s_cfg.get("b_confirm_level"),
                "core_premises": s_cfg.get("core_premises", ""),
            },
        }

    def update_sentinel_config(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        if not isinstance(payload, dict):
            return False, "无效的哨兵配置请求体。", {}
        with self._lock:
            before_dig = sync_schema.canonical_digest(sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config()))
            ok, err = self._apply_sentinel_fields(payload)
            if not ok:
                return False, err, {}
            after_dig = sync_schema.canonical_digest(sync_schema.sentinel_cfg_to_sync_state(self.get_sentinel_config()))
            if after_dig != before_dig:
                s_cur = self.cfg.setdefault("sentinel", sentinel.default_sentinel_config())
                s_cur["sync_revision"] = max(0, int(s_cur.get("sync_revision", 0) or 0)) + 1
                s_cur["sync_updated_at"] = datetime.now(watcher.BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
                s_cur["sync_source"] = "web"
            watcher.save_config(self.config_path, self.cfg)
            self._refresh_snapshot_positions_locked()
            s_cfg = self.get_sentinel_config()
            self.logger.info("已更新盘面哨兵参数（持仓 %s 份，成本 %s）。", s_cfg["position_shares"], s_cfg["cost_price"])
        return True, "哨兵参数已保存", self.get_sentinel_payload()

    def run_nightly_review_now(self, push: bool = False) -> tuple[bool, str, dict[str, Any]]:
        if not self._nightly_lock.acquire(blocking=False):
            return False, "已有晚间复盘任务正在生成中，请稍候片刻。", {}
        try:
            with self._lock:
                cfg_snap = json.loads(json.dumps(self.cfg))
                ai_cfg = cfg_snap.get("ai") or {}
                if not str(ai_cfg.get("api_key", "")).strip():
                    return False, "请先在「账号与监控策略 → AI 情绪与干货总结」填入 API Key 并保存。", {}
                state_work = json.loads(json.dumps(self.state))
                snap_cur = dict(self.sentinel_snapshot)
                recent_posts_path = self.logs_dir / "recent_posts.jsonl"
            try:
                review = sentinel.check_nightly_review_once(
                    cfg=cfg_snap,
                    state=state_work,
                    snapshot=snap_cur,
                    recent_posts_path=recent_posts_path,
                    crowd_jsonl_path=self.crowd_jsonl_path,
                    review_path=self.nightly_review_path,
                    logger=self.logger,
                    force=True,
                    push_override=bool(push),
                    snapshot_path=self.sentinel_snapshot_path,
                )
                if review is None:
                    return False, "晚间复盘生成失败，请检查 AI Base URL / API Key / 模型名（详见运行日志）。", self.get_sentinel_payload()
                with self._lock:
                    self._merge_state_locked("sentinel", state_work)
                    watcher.save_state(self.state_path, self.state)
                    self.latest_nightly_review = review
                    latest_snap = sentinel.load_sentinel_snapshot(self.sentinel_snapshot_path)
                    if latest_snap:
                        self.sentinel_snapshot = latest_snap
                msg = f"盘后复盘剧本已生成（{review['model']}，参考阿狼 {review['alang_count']} 条发言）"
                if push:
                    msg += "，已推送至手机通知渠道"
                return True, msg, self.get_sentinel_payload()
            except Exception as exc:
                self.logger.warning("手动生成晚间复盘失败：%s", exc)
                return False, str(exc), {}
        finally:
            self._nightly_lock.release()

    def ask_sentinel_ai_now(self, question: str) -> tuple[bool, str, dict[str, Any]]:
        q_clean = str(question or "").strip()[:300]
        if not q_clean:
            return False, "请输入要询问盘面 AI 参谋的问题。", {}
        with self._lock:
            cfg_snap = json.loads(json.dumps(self.cfg))
            ai_cfg = cfg_snap.get("ai") or {}
            if not str(ai_cfg.get("api_key", "")).strip():
                return False, "请先在「账号与监控策略 → AI 情绪与干货总结」填入 API Key 并保存。", {}
            state_work = json.loads(json.dumps(self.state))
            snap_cur = dict(self.sentinel_snapshot)
            crowd_snap = list(self.crowd_posts)[:40]
            recent_posts_path = self.logs_dir / "recent_posts.jsonl"
            last_poll = float((state_work.get("sentinel") or {}).get("last_poll_ts", 0.0) or 0.0)

        if not snap_cur or not (snap_cur.get("symbol") or {}).get("price") or (time.time() - last_poll) >= 30:
            try:
                refreshed = sentinel.check_sentinel_once(
                    cfg_snap,
                    state_work,
                    self.sentinel_snapshot_path,
                    self.logger,
                    force=True,
                )
                if refreshed and (refreshed.get("symbol") or {}).get("price"):
                    snap_cur = refreshed
                    with self._lock:
                        self._merge_state_locked("sentinel", state_work)
                        watcher.save_state(self.state_path, self.state)
                        self.sentinel_snapshot = refreshed
            except Exception as exc:
                self.logger.warning("实时问答前刷新行情失败（沿用现有快照）：%s", exc)

        days = max(1, int((cfg_snap.get("sentinel") or {}).get("nightly_review_days", 5) or 5))
        alang_posts = sentinel.collect_recent_alang_posts(recent_posts_path, days=days, max_posts=25)
        reply = sentinel.ask_sentinel_ai(
            cfg=cfg_snap,
            snapshot=snap_cur,
            question=q_clean,
            alang_posts=alang_posts,
            crowd_posts=crowd_snap,
            logger=self.logger,
        )
        if reply is None:
            return False, "AI 参谋暂时未响应，请检查 API Key / 模型名或稍后重试。", {}
        return True, f"AI 参谋已回复（{reply['model']}）", reply

    def run_screener_now(self, push: bool = False, date_str: str = "") -> tuple[bool, str, dict[str, Any]]:
        if not self._screener_lock.acquire(blocking=False):
            return False, "已有双跌停筛选任务正在执行中，请稍候片刻。", {}
        try:
            with self._lock:
                cfg_snap = json.loads(json.dumps(self.cfg))
                state_work = json.loads(json.dumps(self.state))
            try:
                res = screener.check_screener_once(
                    cfg=cfg_snap,
                    state=state_work,
                    screen_path=self.screener_path,
                    logger=self.logger,
                    force=True,
                    push_override=bool(push),
                    date_yyyymmdd=str(date_str or "").strip(),
                )
                if res is None:
                    return False, "双跌停筛选未返回结果。", self.get_sentinel_payload()
                with self._lock:
                    self._merge_state_locked("screener", state_work)
                    watcher.save_state(self.state_path, self.state)
                    self.latest_screen = res
                cands = res.get("candidates") or []
                msg = f"缩量双跌停筛选完成（{res.get('date')}）：跌停池 {res.get('pool_total', 0)} 只，入围 {len(cands)} 只"
                if push:
                    msg += "，已推送手机"
                return True, msg, self.get_sentinel_payload()
            except Exception as exc:
                self.logger.warning("手动运行双跌停筛选失败：%s", exc)
                return False, str(exc), {}
        finally:
            self._screener_lock.release()

    def refresh_sentinel_now(self) -> tuple[bool, str, dict[str, Any]]:
        with self._lock:
            cfg_snap = json.loads(json.dumps(self.cfg))
            state_work = json.loads(json.dumps(self.state))
        try:
            snap = sentinel.check_sentinel_once(
                cfg_snap,
                state_work,
                self.sentinel_snapshot_path,
                self.logger,
                force=True,
            )
            with self._lock:
                self._merge_state_locked("sentinel", state_work)
                watcher.save_state(self.state_path, self.state)
                if snap:
                    self.sentinel_snapshot = snap
            if not snap or not (snap.get("symbol") or {}).get("price"):
                return False, "拉取盘面行情失败，请稍后重试。", self.get_sentinel_payload()
            sym = snap.get("symbol") or {}
            return True, f"盘面已更新：{sym.get('name', '')} {sym.get('price')} ({sym.get('chg_pct', 0):+.2f}%)", self.get_sentinel_payload()
        except Exception as exc:
            self.logger.warning("手动刷新盘面哨兵失败：%s", exc)
            return False, str(exc), {}

    def _run_scheduled_nightly_job(self, cfg_snap: dict[str, Any], snap_cur: dict[str, Any]) -> None:
        if not self._nightly_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                state_work = json.loads(json.dumps(self.state))
            nightly_updated = sentinel.check_nightly_review_once(
                cfg=cfg_snap,
                state=state_work,
                snapshot=snap_cur,
                recent_posts_path=(self.logs_dir / "recent_posts.jsonl"),
                crowd_jsonl_path=self.crowd_jsonl_path,
                review_path=self.nightly_review_path,
                logger=self.logger,
                snapshot_path=self.sentinel_snapshot_path,
            )
            with self._lock:
                self._merge_state_locked("sentinel", state_work)
                watcher.save_state(self.state_path, self.state)
                if nightly_updated:
                    self.latest_nightly_review = nightly_updated
                    reloaded_snap = sentinel.load_sentinel_snapshot(self.sentinel_snapshot_path)
                    if reloaded_snap:
                        self.sentinel_snapshot = reloaded_snap
        except Exception as n_exc:
            self.logger.warning("晚间复盘异步检查异常（不影响主作者监控）：%s", n_exc)
        finally:
            self._nightly_lock.release()

    def _run_scheduled_screener_job(self, cfg_snap: dict[str, Any]) -> None:
        if not self._screener_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                state_work = json.loads(json.dumps(self.state))
            screen_updated = screener.check_screener_once(
                cfg=cfg_snap,
                state=state_work,
                screen_path=self.screener_path,
                logger=self.logger,
            )
            with self._lock:
                self._merge_state_locked("screener", state_work)
                watcher.save_state(self.state_path, self.state)
                if screen_updated:
                    self.latest_screen = screen_updated
        except Exception as sc_exc:
            self.logger.warning("双跌停筛选异步检查异常（不影响主作者监控）：%s", sc_exc)
        finally:
            self._screener_lock.release()

    def _loop(self) -> None:
        tracker = watcher.FailureTracker()
        self.logger.info("VPS 后台高频监控线程已启动。")

        while not self._stop_event.is_set():
            # 在本轮开始前清掉唤醒信号，确保轮询期间触发的 stop() 或 check-now 绝不会被吞掉
            self._wake_event.clear()
            now_bj = datetime.now(watcher.BEIJING_TZ)
            is_trading = watcher.is_a_share_trading_time(now_bj)
            with self._lock:
                self.status_mode = "trading" if is_trading else "off_hours"
                self.status_text = "交易时段高频监控中" if is_trading else "非交易时段低频监控中"
                cfg_snap = json.loads(json.dumps(self.cfg))
                state_work = json.loads(json.dumps(self.state))
                archive_path = self.archive_path
                snap_for_nightly = dict(self.sentinel_snapshot)

            try:
                new_posts = watcher.check_once(cfg_snap, state_work, archive_path, self.logger)
                crowd_updated: tuple[list[dict[str, Any]], dict[str, Any]] | None = None
                try:
                    crowd_updated = watcher.check_crowd_once(
                        cfg_snap,
                        state_work,
                        self.crowd_jsonl_path,
                        self.logger,
                    )
                except Exception as c_exc:
                    self.logger.warning("全楼观察检查异常（不影响主作者监控）：%s", c_exc)
                sentinel_updated: dict[str, Any] | None = None
                try:
                    sentinel_updated = sentinel.check_sentinel_once(
                        cfg_snap,
                        state_work,
                        self.sentinel_snapshot_path,
                        self.logger,
                    )
                except Exception as s_exc:
                    self.logger.warning("盘面哨兵检查异常（不影响主作者监控）：%s", s_exc)

                with self._lock:
                    self._merge_state_locked("watcher", state_work)
                    self._merge_state_locked("crowd", state_work)
                    self._merge_state_locked("sentinel", state_work)
                    watcher.save_state(self.state_path, self.state)
                    self.last_error = ""
                    if crowd_updated is not None:
                        self.crowd_posts, self.crowd_summary = crowd_updated
                        self.latest_ai_summary = watcher.load_latest_ai_summary(self.ai_summary_path)
                    if sentinel_updated:
                        self.sentinel_snapshot = sentinel_updated
                        snap_for_nightly = dict(sentinel_updated)
                    state_snap = dict(self.state)

                # 将可能耗时 30~300s 的晚间复盘与全市场双跌停筛选交给异步后台池，绝不阻塞高频盯盘主循环
                if not self._stop_event.is_set():
                    if self._nightly_future is None or self._nightly_future.done():
                        self._nightly_future = self._bg_jobs.submit(
                            self._run_scheduled_nightly_job,
                            cfg_snap,
                            snap_for_nightly,
                        )
                    if self._screener_future is None or self._screener_future.done():
                        self._screener_future = self._bg_jobs.submit(
                            self._run_scheduled_screener_job,
                            cfg_snap,
                        )

                if new_posts:
                    self._record_posts(new_posts, is_preview=False)
                tracker.record_success(cfg_snap, self.logger)
                now_after = datetime.now(watcher.BEIJING_TZ)
                if watcher.is_burst_mode_active(cfg_snap, now_after, state=state_snap):
                    with self._lock:
                        self.status_mode = "burst"
                        self.status_text = "连发爆发跟盯中"
                sleep_sec = watcher.compute_next_sleep_seconds(cfg_snap, now_after, state=state_snap)
            except watcher.NgaAuthOrLimitError as exc:
                self.logger.error("触发安全保护：%s", exc)
                if exc.requires_pause:
                    watcher.send_notifications(
                        "[报警] NGA 阿狼监控已自动暂停",
                        f"{exc}\n\n请登录 VPS 网页后台更新 UID/CID 后重新点击启动。",
                        f"https://bbs.nga.cn/read.php?tid={cfg_snap['tid']}&authorid={cfg_snap['author_id']}",
                        cfg_snap.get("notify", {}),
                        self.logger,
                        level="timeSensitive",
                    )
                    with self._lock:
                        self.is_running = False
                        self.status_mode = "paused"
                        self.status_text = "已暂停（需检查 UID/CID）"
                        self.last_error = str(exc)
                        self.next_check_ts = 0.0
                    return
                err_cnt = tracker.record_error(str(exc), cfg_snap, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=True)
                with self._lock:
                    self.last_error = str(exc)
                self.logger.warning("限流退避（第 %d 次），等待 %d 秒后再试。", err_cnt, sleep_sec)
            except watcher.NgaFetchError as exc:
                err_cnt = tracker.record_error(str(exc), cfg_snap, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=False)
                with self._lock:
                    self.last_error = str(exc)
                self.logger.warning("抓取异常（第 %d 次）：%s；%d 秒后重试。", err_cnt, exc, sleep_sec)
            except Exception as exc:
                err_cnt = tracker.record_error(str(exc), cfg_snap, self.logger)
                sleep_sec = watcher.compute_error_backoff_seconds(err_cnt, is_trading=is_trading, is_rate_limit=False)
                with self._lock:
                    self.last_error = str(exc)
                self.logger.error("未知异常（第 %d 次）：%s；%d 秒后重试。", err_cnt, exc, sleep_sec)

            if self._stop_event.is_set():
                break
            with self._lock:
                self.next_check_ts = time.time() + sleep_sec
            self._wake_event.wait(timeout=sleep_sec)


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>NGA -阿狼- 高频监控后台</title>
<style>
  :root {
    --bg: #0f172a;
    --card: #1e293b;
    --card-2: #0b1220;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --green: #10b981;
    --blue: #3b82f6;
    --red: #ef4444;
    --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .wrap { max-width: 980px; margin: 0 auto; padding: 16px; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    margin-bottom: 14px;
  }
  .topbar {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
  }
  .brand { font-size: 18px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  .pill {
    font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 999px;
    background: #334155; color: #e2e8f0;
  }
  .pill.trading { background: #065f46; color: #a7f3d0; }
  .pill.burst { background: #92400e; color: #fde68a; }
  .pill.off_hours { background: #1e3a8a; color: #bfdbfe; }
  .pill.paused { background: #9a3412; color: #fed7aa; }
  .meta-row { display: flex; flex-wrap: wrap; gap: 14px; font-size: 13px; color: var(--muted); margin-top: 8px; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  button {
    border: 1px solid var(--border);
    background: #334155;
    color: var(--text);
    padding: 8px 14px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  button:hover { filter: brightness(1.12); }
  button.primary { background: var(--green); border-color: var(--green); color: #022c22; }
  button.danger { background: var(--red); border-color: var(--red); color: #fff; }
  button.blue { background: var(--blue); border-color: var(--blue); color: #fff; }
  .tabs { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }
  .tab-btn { background: transparent; border: 1px solid var(--border); color: var(--muted); }
  .tab-btn.active { background: var(--blue); border-color: var(--blue); color: #fff; }
  .panel { display: none; }
  .panel.active { display: block; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  input[type="text"], input[type="password"], input[type="number"] {
    width: 100%;
    padding: 9px 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card-2);
    color: var(--text);
    font-size: 14px;
  }
  .inline-input { display: flex; gap: 6px; }
  .check-row { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 12px; font-size: 14px; }
  .check-row label { display: flex; align-items: center; gap: 6px; color: var(--text); font-size: 14px; margin: 0; cursor: pointer; }
  .post {
    background: var(--card-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    margin-bottom: 10px;
  }
  .post-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 13px; }
  .badge { font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 5px; }
  .badge.market { background: #dc2626; color: #fff; }
  .badge.chat { background: #475569; color: #e2e8f0; }
  .badge.urgent { background: #d97706; color: #fff; }
  .badge.edited { background: #7c3aed; color: #fff; }
  .badge.watch { background: #2563eb; color: #fff; }
  .badge.hot { background: #b45309; color: #fef3c7; }
  .crowd-summary {
    background: var(--card-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    margin-bottom: 12px;
  }
  .chip-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; align-items: center; }
  .chip {
    font-size: 12px; padding: 3px 9px; border-radius: 999px;
    background: #1e293b; border: 1px solid var(--border); color: #cbd5e1;
    cursor: pointer; user-select: none;
  }
  .chip:hover { border-color: var(--blue); color: #fff; }
  .chip.watch-chip { background: rgba(37, 99, 235, 0.18); border-color: #3b82f6; color: #bfdbfe; }
  .sent-bar {
    display: flex; height: 7px; border-radius: 999px; overflow: hidden;
    background: #334155; margin-top: 6px; max-width: 340px;
  }
  .sent-bull { background: #ef4444; }
  .sent-bear { background: #10b981; }
  .ai-card {
    background: linear-gradient(135deg, rgba(59, 130, 246, 0.12), rgba(16, 185, 129, 0.08));
    border: 1px solid rgba(59, 130, 246, 0.42);
    border-radius: 10px;
    padding: 12px 14px;
    margin-bottom: 12px;
    display: none;
  }
  .ai-body { white-space: pre-wrap; font-size: 13px; color: #e2e8f0; margin-top: 6px; line-height: 1.6; }
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-top: 10px; }
  .kpi-box { background: var(--card-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .kpi-label { font-size: 11px; color: var(--muted); }
  .kpi-val { font-size: 17px; font-weight: 700; margin-top: 2px; }
  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .up-color { color: #f87171; }
  .dn-color { color: #34d399; }
  .range-wrap { background: var(--card-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-top: 12px; }
  .range-track { position: relative; height: 10px; border-radius: 999px; background: #334155; margin: 14px 0 10px; }
  .range-zone { position: absolute; top: 0; bottom: 0; border-radius: 999px; background: rgba(59, 130, 246, 0.35); border: 1px solid rgba(59, 130, 246, 0.7); }
  .range-dot { position: absolute; top: -5px; width: 14px; height: 20px; border-radius: 4px; background: #f59e0b; border: 2px solid #fff; transform: translateX(-50%); }
  .range-labels { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: #cbd5e1; justify-content: space-between; }
  .alert-item { background: var(--card-2); border-left: 3px solid var(--amber); border-radius: 6px; padding: 8px 10px; margin-bottom: 8px; font-size: 13px; }
  .btn-xs { padding: 3px 9px; font-size: 12px; border-radius: 6px; margin-left: auto; }
  .sec-title { margin: 16px 0 8px; padding-top: 12px; border-top: 1px solid var(--border); font-size: 14px; color: #cbd5e1; font-weight: 700; }
  .quote-pill {
    margin-top: 8px;
    padding: 5px 9px;
    border-radius: 6px;
    background: rgba(16, 185, 129, 0.10);
    border: 1px solid rgba(16, 185, 129, 0.25);
    color: #a7f3d0;
    font-size: 12px;
  }
  .img-grid { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
  .img-grid img {
    max-width: 240px; max-height: 180px; border-radius: 8px;
    border: 1px solid var(--border); object-fit: cover;
  }
  .quote {
    border-left: 3px solid var(--blue);
    background: rgba(59, 130, 246, 0.08);
    padding: 6px 10px;
    margin: 6px 0 8px;
    border-radius: 0 6px 6px 0;
    color: #cbd5e1;
    font-size: 13px;
    white-space: pre-wrap;
  }
  .body { white-space: pre-wrap; font-size: 14px; color: #f8fafc; }
  .post-foot { margin-top: 8px; font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; }
  a { color: #60a5fa; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .log-box {
    background: #020617;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px;
    height: 420px;
    overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12px;
    white-space: pre-wrap;
  }
  .log-WARNING { color: #fbbf24; }
  .log-ERROR { color: #f87171; }
  .toast {
    position: fixed; right: 16px; bottom: 16px;
    background: #0f172a; border: 1px solid var(--blue); color: #fff;
    padding: 10px 14px; border-radius: 8px; font-size: 13px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45); display: none; z-index: 999;
  }
  .login-box { max-width: 380px; margin: 12vh auto; }
  .hint { font-size: 12px; color: var(--muted); margin-top: 6px; }
  .err-banner {
    background: rgba(239, 68, 68, 0.14); border: 1px solid #ef4444;
    color: #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-top: 10px; display: none;
  }
</style>
</head>
<body>
<div class="wrap">
  <!-- 登录界面 -->
  <div id="loginView" class="card login-box" style="display:none;">
    <h2 style="margin-top:0;">NGA -阿狼- 监控后台登录</h2>
    <p class="hint">保护你的 NGA Cookie 与手机推送令牌，请输入后台访问密码。</p>
    <label for="loginPw">访问密码</label>
    <input id="loginPw" type="password" placeholder="输入 config.json 中的后台密码" onkeydown="if(event.key==='Enter') doLogin()" />
    <div style="margin-top:12px;">
      <button class="blue" style="width:100%;" onclick="doLogin()">登录后台</button>
    </div>
    <div id="loginErr" class="err-banner"></div>
  </div>

  <!-- 主管理后台 -->
  <div id="appView" style="display:none;">
    <div class="card">
      <div class="topbar">
        <div class="brand">
          <span>NGA -阿狼- 高频监控</span>
          <span id="statusPill" class="pill">加载中...</span>
        </div>
        <button onclick="doLogout()">退出登录</button>
      </div>
      <div class="meta-row">
        <span id="metaCountdown">下次检查：--</span>
        <span id="metaBaseline">当前基线 pid：--</span>
        <span id="metaLastCheck">上次检查：--</span>
        <span id="metaServerTime">北京时间：--</span>
      </div>
      <div id="errBanner" class="err-banner"></div>
      <div class="actions">
        <button id="btnToggle" class="primary" onclick="toggleMonitor()">▶ 启动高频监控</button>
        <button onclick="checkNow()">⚡ 立即检查一次</button>
        <button onclick="previewLatest()">👀 查看最新 5 条</button>
        <button onclick="testNotify()">🔔 测试手机推送</button>
        <button onclick="window.open('/api/archive/download', '_blank')">📥 下载 Markdown 存档</button>
      </div>
    </div>

    <div class="tabs">
      <button class="tab-btn active" onclick="switchTab('feed', this)">阿狼发言流</button>
      <button class="tab-btn" onclick="switchTab('crowd', this)">👀 全楼观察</button>
      <button class="tab-btn" onclick="switchTab('sentinel', this)">📈 盘面哨兵</button>
      <button class="tab-btn" onclick="switchTab('account', this)">账号与监控策略</button>
      <button class="tab-btn" onclick="switchTab('push', this)">手机推送渠道</button>
      <button class="tab-btn" onclick="switchTab('logs', this)">实时运行日志</button>
    </div>

    <!-- Tab 1: 发言流 -->
    <div id="panel-feed" class="panel active card">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:8px;">
        <div style="display:flex; gap:8px;">
          <button id="fltAll" class="blue" onclick="setFilter('all')">全部发言</button>
          <button id="fltMarket" onclick="setFilter('market')">只看 [盘面]</button>
        </div>
        <span class="hint">页面每 8 秒自动同步一次最新状态与发言</span>
      </div>
      <div id="feedList"><p class="hint">暂无捕获记录，点击上方“查看最新 5 条”可立即预览验证。</p></div>
    </div>

    <!-- Tab 1.5: 全楼观察 -->
    <div id="panel-crowd" class="panel card">
      <div id="crowdSummaryBox" class="crowd-summary">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <div>
            <strong>全楼情绪与热议温度</strong>
            <span id="crowdMeta" class="hint" style="margin-left:8px;">加载中...</span>
          </div>
          <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <button onclick="runAiSummary(false)">🤖 AI 解读全楼</button>
            <button onclick="runAiSummary(true)">📤 AI 总结推手机</button>
            <button class="blue" onclick="refreshCrowdNow()">🔄 立即刷新全楼</button>
          </div>
        </div>
        <div id="crowdSentRow" class="hint" style="margin-top:6px;">暂无统计，点击右侧“立即刷新全楼”即可抓取最新楼友讨论。</div>
        <div class="sent-bar"><div id="sentBullBar" class="sent-bull" style="width:50%;"></div><div id="sentBearBar" class="sent-bear" style="width:50%;"></div></div>
        <div id="crowdTopics" class="chip-row"></div>
        <div id="crowdWatchBar" class="chip-row"></div>
      </div>

      <div id="aiSummaryCard" class="ai-card">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <strong>🤖 AI 全楼盘面与情绪解读</strong>
          <span id="aiSummaryMeta" class="hint" style="margin:0;"></span>
        </div>
        <div id="aiSummaryBody" class="ai-body"></div>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:8px;">
        <div style="display:flex; gap:6px; flex-wrap:wrap;">
          <button id="cfltAll" class="blue" onclick="setCrowdFilter('all')">全部楼友</button>
          <button id="cfltHot" onclick="setCrowdFilter('hot')">🔥 高赞</button>
          <button id="cfltWatch" onclick="setCrowdFilter('watch')">👀 副观察名单</button>
          <button id="cfltLong" onclick="setCrowdFilter('long')">📝 长文/带图干货</button>
        </div>
        <input id="crowdSearch" type="text" placeholder="按关键词/昵称筛选，如 170、化工、安集..." style="max-width:260px; padding:6px 10px; font-size:13px;" oninput="renderCrowd()" />
      </div>
      <div id="crowdList"><p class="hint">暂无全楼缓存，后台每 90 秒自动抓取或点击上方“立即刷新全楼”。</p></div>
    </div>

    <!-- Tab 1.8: 盘面哨兵 -->
    <div id="panel-sentinel" class="panel card">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
        <div>
          <strong>📈 盘面策略哨兵（均线 / BOLL / 3700 / 大光风向标）</strong>
          <span id="sentUpdated" class="hint" style="margin-left:8px;">等待首次扫描</span>
        </div>
        <div style="display:flex; gap:6px; flex-wrap:wrap;">
          <button class="blue" onclick="refreshSentinelNow()">🔄 立即扫描盘面</button>
          <button onclick="runAiSummary(false)">🤖 AI 融合参谋</button>
          <button onclick="runAiSummary(true)">📤 融合参谋推手机</button>
          <button class="primary" onclick="runNightlyReview(false)">🌙 生成今晚复盘剧本</button>
          <button onclick="runNightlyReview(true)">📤 复盘推手机</button>
          <button onclick="runScreenerNow(false)">🎯 跑双跌停筛选</button>
          <button onclick="runScreenerNow(true)">📤 筛选推手机</button>
        </div>
      </div>

      <div id="sentEcoBar" class="hint" style="margin-top:8px;"></div>
      <div id="sentKpis" class="kpi-grid">
        <div class="kpi-box"><div class="kpi-label">主标的</div><div class="kpi-val">--</div></div>
      </div>

      <div class="range-wrap">
        <div style="display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px; font-size:13px;">
          <strong>箱体 & BOLL 位置标尺</strong>
          <span id="sentRangeHint" class="hint" style="margin:0;">--</span>
        </div>
        <div class="range-track">
          <div id="sentRangeBox" class="range-zone" style="left:15%; width:70%;"></div>
          <div id="sentRangeDot" class="range-dot" style="left:50%;"></div>
        </div>
        <div id="sentTechLabels" class="range-labels"></div>
      </div>

      <div id="sentGauges" class="kpi-grid"></div>
      <div id="sentStrategyGrid" class="kpi-grid" style="margin-top:10px;"></div>

      <div class="ai-card" style="margin-top:12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <strong>💬 随时问盘面 AI 参谋（实时行情 + 5日阿狼 + 当前持仓）</strong>
          <span id="sentAskMeta" class="hint" style="margin:0;"></span>
        </div>
        <div style="display:flex; gap:8px; margin-top:8px; flex-wrap:wrap;">
          <input id="sentAskInput" type="text" placeholder="输入问题，例如：现在半导体算圣诞树吗，588170 和太辰光怎么操作？" style="flex:1; min-width:220px;" onkeydown="if(event.key==='Enter')askSentinelAi()" />
          <button class="primary" onclick="askSentinelAi()">🚀 发送提问</button>
        </div>
        <div style="display:flex; gap:6px; margin-top:8px; flex-wrap:wrap;">
          <button type="button" onclick="quickAskAi('现在算真突破还是圣诞树？')">📌 真突破还是圣诞树？</button>
          <button type="button" onclick="quickAskAi('588170与太辰光现在该怎么动？')">📊 持仓怎么动？</button>
          <button type="button" onclick="quickAskAi('结合阿狼最新发言点评当前盘面与风向标')">🐺 结合阿狼最新点评</button>
        </div>
        <div id="sentAskResp" class="ai-body" style="margin-top:8px;"></div>
      </div>

      <div id="sentAiCard" class="ai-card" style="margin-top:12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <strong>🤖 最新 AI 盘面+帖子融合参谋</strong>
          <span id="sentAiMeta" class="hint" style="margin:0;"></span>
        </div>
        <div id="sentAiBody" class="ai-body"></div>
      </div>

      <div id="sentNightlyCard" class="ai-card" style="margin-top:12px; border-color:#818cf8; background:#0f172a;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <strong>🌙 盘后深度复盘 & 明日条件单剧本</strong>
          <span id="sentNightlyMeta" class="hint" style="margin:0;"></span>
        </div>
        <div id="sentNightlyBody" class="ai-body"></div>
      </div>

      <div id="sentScreenerCard" class="ai-card" style="margin-top:12px; border-color:#34d399; background:#0f172a;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <strong>🎯 缩量双跌停 · 六条焚决（边缘打野模块·固定小仓 / 含近7日龙虎榜）</strong>
          <span id="sentScreenerMeta" class="hint" style="margin:0;"></span>
        </div>
        <div id="sentScreenerBody" class="ai-body"></div>
      </div>

      <div class="sec-title">🔔 今日已触发盘面信号</div>
      <div id="sentAlerts"><p class="hint">今日暂无触发记录（仅交易时段 09:32–14:58 自动检测并推送，同规则不重复刷屏）。</p></div>

      <div class="sec-title">⚙️ 个人持仓与哨兵阈值（修改后立即生效）</div>
      <div class="grid">
        <div>
          <label>主标的代码（如 sh588170）</label>
          <input id="sCfgSymbol" type="text" placeholder="sh588170" />
        </div>
        <div>
          <label>当前底仓份数</label>
          <input id="sCfgShares" type="number" />
        </div>
        <div>
          <label>摊薄成本价</label>
          <input id="sCfgCost" type="number" step="0.0001" />
        </div>
        <div>
          <label>可用现金（元）</label>
          <input id="sCfgCash" type="number" step="0.01" />
        </div>
        <div>
          <label>箱体下沿（低吸观察）</label>
          <input id="sCfgBoxLow" type="number" step="0.001" />
        </div>
        <div>
          <label>箱体上沿（高抛做T）</label>
          <input id="sCfgBoxHigh" type="number" step="0.001" />
        </div>
        <div>
          <label>破位止损红线</label>
          <input id="sCfgStop" type="number" step="0.001" />
        </div>
        <div>
          <label>上证 B 反确认线（默认 3700）</label>
          <input id="sCfgBLevel" type="number" step="1" />
        </div>
        <div>
          <label>上证下方防线（默认 3600）</label>
          <input id="sCfgIdxSup" type="number" step="1" />
        </div>
        <div>
          <label>风向标缩量线（亿，默认 135）</label>
          <input id="sCfgGaugeShrink" type="number" step="1" />
        </div>
        <div>
          <label>风向标回落警报（%，默认 3.0）</label>
          <input id="sCfgGaugePb" type="number" step="0.1" />
        </div>
        <div>
          <label>5 分钟急拉/急杀阈值（%，默认 1.5）</label>
          <input id="sCfgSurge" type="number" step="0.1" />
        </div>
        <div>
          <label>交易时段扫描间隔（秒，最低 20）</label>
          <input id="sCfgInt" type="number" />
        </div>
        <div>
          <label>每晚自动复盘时间（北京时间 HH:MM）</label>
          <input id="sCfgNightlyTime" type="text" placeholder="20:30" />
        </div>
        <div>
          <label>复盘回溯阿狼发言天数（天）</label>
          <input id="sCfgNightlyDays" type="number" min="1" max="14" />
        </div>
        <div>
          <label>晚间复盘模型（留空默认沿用 deepseek-flash）</label>
          <input id="sCfgNightlyModel" type="text" placeholder="留空默认沿用 deepseek-flash" />
        </div>
        <div>
          <label>双跌停筛选时间（工作日 HH:MM）</label>
          <input id="sCfgScreenTime" type="text" placeholder="20:05" />
        </div>
      </div>
      <div style="margin-top:10px;">
        <label>辅助持仓（每行一条：代码,名称,股数,成本价，例如 sz300570,太辰光,100,131.2925）</label>
        <textarea id="sCfgExtra" rows="2" placeholder="sz300570,太辰光,100,131.2925"></textarea>
      </div>
      <div style="margin-top:10px;">
        <label>当前核心大局观与前提（含失效条件，同时注入盘中与晚间复盘 Prompt）</label>
        <textarea id="sCfgPremises" rows="4" placeholder="例如：放量做半导体、缩量做题材；外围大跌且海外链未出大红K时狗队护科创50..."></textarea>
      </div>
      <div class="check-row">
        <label><input id="sCfgEnabled" type="checkbox" /> 开启盘面策略哨兵</label>
        <label><input id="sCfgFade" type="checkbox" /> 检测急跌后“放转缩”</label>
        <label><input id="sCfgMa55" type="checkbox" /> 开启 15m/60m MA20·55·233 提醒</label>
        <label><input id="sCfgTWindow" type="checkbox" /> 开启黄白线做T禁买红线/低开缺口卖点</label>
        <label><input id="sCfgProfitGuard" type="checkbox" /> 开启盈利单 5 日线利润保护</label>
        <label><input id="sCfgDive" type="checkbox" /> 开启“防跳水·权重背离”预警</label>
        <label><input id="sCfgAiAlert" type="checkbox" /> 触发盘面告警自动附带 AI 研判</label>
        <label><input id="sCfgPush" type="checkbox" /> 盘中信号推手机</label>
        <label><input id="sCfgNightlyEnabled" type="checkbox" /> 工作日每晚自动复盘</label>
        <label><input id="sCfgNightlyPush" type="checkbox" /> 晚间复盘完成推手机</label>
        <label><input id="sCfgScreenEnabled" type="checkbox" /> 开启每日双跌停筛选</label>
        <label><input id="sCfgScreenPush" type="checkbox" /> 双跌停筛选推手机</label>
      </div>
      <div class="actions">
        <button class="primary" onclick="saveSentinelConfig()">💾 保存哨兵参数</button>
      </div>
    </div>

    <!-- Tab 2: 账号与监控设置 -->
    <div id="panel-account" class="panel card">
      <div class="grid">
        <div>
          <label>NGA 账号 UID（ngaPassportUid）</label>
          <input id="cfgUid" type="text" placeholder="例如：12345678" />
        </div>
        <div>
          <label>NGA 登录 CID（ngaPassportCid）</label>
          <div class="inline-input">
            <input id="cfgCid" type="password" placeholder="粘贴你的 ngaPassportCid" />
            <button type="button" onclick="toggleSecret('cfgCid')">显隐</button>
          </div>
        </div>
        <div>
          <label>目标帖子 TID</label>
          <input id="cfgTid" type="number" />
        </div>
        <div>
          <label>目标作者 UID（阿狼为 150058）</label>
          <input id="cfgAuthor" type="number" />
        </div>
        <div>
          <label>交易时段最小间隔（秒，最低 10）</label>
          <input id="cfgTradeMin" type="number" />
        </div>
        <div>
          <label>交易时段最大间隔（秒）</label>
          <input id="cfgTradeMax" type="number" />
        </div>
        <div>
          <label>连发爆发期最小间隔（秒，最低 8）</label>
          <input id="cfgBurstMin" type="number" />
        </div>
        <div>
          <label>连发爆发期最大间隔（秒）</label>
          <input id="cfgBurstMax" type="number" />
        </div>
        <div>
          <label>爆发期持续时长（秒，0 表示关闭）</label>
          <input id="cfgBurstDur" type="number" />
        </div>
        <div>
          <label>非交易时段最小间隔（秒）</label>
          <input id="cfgOffMin" type="number" />
        </div>
        <div>
          <label>非交易时段最大间隔（秒）</label>
          <input id="cfgOffMax" type="number" />
        </div>
        <div>
          <label>附加行情代码（逗号分隔，如 sh000688,sh588170）</label>
          <input id="cfgQuoteCodes" type="text" placeholder="sh000688,sh588170" />
        </div>
        <div>
          <label>积压合并推送阈值（条，0=关闭合并）</label>
          <input id="cfgBatchMerge" type="number" />
        </div>
        <div>
          <label>连续抓取失败告警阈值（次）</label>
          <input id="cfgErrAlert" type="number" />
        </div>
        <div>
          <label>换新帖巡检间隔（交易时段分钟）</label>
          <input id="cfgThreadInt" type="number" />
        </div>
        <div>
          <label>重点强提醒关键词（命中则 Bark 穿透专注模式，逗号分隔）</label>
          <input id="cfgUrgentKws" type="text" placeholder="加仓,减仓,清仓,止损,二买,170,588170,半导体,放量,跳水" />
        </div>
        <div>
          <label>修改后台登录密码（留空则不修改，至少 6 位）</label>
          <input id="cfgNewPw" type="password" placeholder="不修改请留空" />
        </div>
      </div>

      <div class="check-row">
        <label><input id="cfgMuteChat" type="checkbox" /> 静音 [闲聊/追剧] 推送（仍自动写入存档）</label>
        <label><input id="cfgAutoStart" type="checkbox" /> VPS 重启后自动开启监控</label>
        <label><input id="cfgAttachQuote" type="checkbox" /> 盘面推送附带实时行情与两市成交额</label>
        <label><input id="cfgDetectEdits" type="checkbox" /> 检测原楼二次编辑补充</label>
        <label><input id="cfgCheckThread" type="checkbox" /> 低频检测作者新开主题帖</label>
      </div>

      <div class="sec-title">👀 全楼观察与防刷屏推送设置</div>
      <div class="grid">
        <div>
          <label>全楼观察轮询间隔（交易时段秒，最低 30）</label>
          <input id="cfgCrowdInt" type="number" />
        </div>
        <div>
          <label>每次抓取末页数（1~3 页，默认 2 页约 25~40 楼）</label>
          <input id="cfgCrowdPages" type="number" />
        </div>
        <div>
          <label>全楼高赞推送阈值（赞数 ≥ N 才推手机，默认 12）</label>
          <input id="cfgCrowdHot" type="number" />
        </div>
        <div>
          <label>高赞推手机最小字数（无图短句低于此字数不推，防段子刷屏）</label>
          <input id="cfgCrowdMinChars" type="number" />
        </div>
        <div>
          <label>副观察作者 UID 列表（逗号分隔，也可在全楼页一键关注）</label>
          <input id="cfgCrowdWatch" type="text" placeholder="如：67373702,60764898" />
        </div>
        <div>
          <label>定时观察简报时间点（交易日 HH:MM，逗号分隔）</label>
          <input id="cfgCrowdDigestTimes" type="text" placeholder="10:30,11:32,14:40,15:08" />
        </div>
      </div>
      <div class="check-row">
        <label><input id="cfgCrowdEnabled" type="checkbox" /> 开启全楼观察采集</label>
        <label><input id="cfgCrowdPushWatch" type="checkbox" /> 副观察名单楼友发言推手机</label>
        <label><input id="cfgCrowdPushHot" type="checkbox" /> 全楼高赞神评自动推手机</label>
        <label><input id="cfgCrowdReqMarket" type="checkbox" /> 高赞仅推盘面干货（过滤纯吐槽/闲聊，网页仍保留）</label>
        <label><input id="cfgCrowdDigest" type="checkbox" /> 交易日定时发送全楼情绪与热词简报</label>
      </div>

      <div class="sec-title">🤖 AI 情绪与干货总结（OpenAI 兼容接口，留空则继续使用免费规则）</div>
      <div class="grid">
        <div>
          <label>API Base URL（如 https://api.deepseek.com/v1）</label>
          <input id="cfgAiBaseUrl" type="text" placeholder="https://api.deepseek.com/v1" />
        </div>
        <div>
          <label>API Key（仅保存在本地 config.json）</label>
          <div class="inline-input">
            <input id="cfgAiKey" type="password" placeholder="sk-..." />
            <button type="button" onclick="toggleSecret('cfgAiKey')">显隐</button>
          </div>
        </div>
        <div>
          <label>模型名称（Model）</label>
          <input id="cfgAiModel" type="text" placeholder="deepseek-chat / gemini-2.5-flash" />
        </div>
        <div>
          <label>自定义补充提示词（选填，例如重点关注某些股票）</label>
          <input id="cfgAiPrompt" type="text" placeholder="例如：重点留意 588170 与中际旭创量能讨论" />
        </div>
      </div>
      <div class="check-row">
        <label><input id="cfgAiEnabled" type="checkbox" /> 启用 AI 解读（定时简报自动用 AI 替代规则词典）</label>
        <label><input id="cfgAiDigest" type="checkbox" /> 定时简报时自动调用 AI（失败时无缝降级规则简报）</label>
      </div>

      <div class="actions">
        <button class="primary" onclick="saveConfig()">💾 保存配置</button>
      </div>
      <p class="hint">
        获取方法：浏览器登录 bbs.nga.cn → 按 F12 → Application（应用）→ Cookies → https://bbs.nga.cn → 复制 ngaPassportUid 与 ngaPassportCid。
      </p>
    </div>

    <!-- Tab 3: 手机推送 -->
    <div id="panel-push" class="panel card">
      <p class="hint" style="margin-top:0;">填哪个渠道就推哪个，留空自动关闭。推荐 <strong>Bark + Server酱·Max</strong> 双通道（自动识别 Max <code>scx-...</code>、Server酱³ <code>sctp...</code> 与 Turbo <code>SCT...</code>），也兼容飞书 / 钉钉 / 企业微信 / PushPlus。</p>
      <div class="grid">
        <div>
          <label>iPhone Bark URL（推荐）</label>
          <input id="cfgBark" type="text" placeholder="https://api.day.app/你的Key" />
        </div>
        <div>
          <label>Bark 重点信号铃声（选填，如 bell / minuet，留空默认）</label>
          <input id="cfgBarkSound" type="text" placeholder="留空使用系统默认，重点消息自动穿透专注模式" />
        </div>
        <div>
          <label>Server酱·Max / SC3 / Turbo SendKey（或推送 URL）</label>
          <input id="cfgServerchan" type="text" placeholder="填入 scx-uid-token（Max）/ sctp... / SCT... 或完整 URL" />
        </div>
        <div>
          <label>微信 PushPlus Token（选填）</label>
          <input id="cfgPushplus" type="text" placeholder="粘贴 pushplus.plus 获取的 token" />
        </div>
        <div>
          <label>飞书自定义群机器人 Webhook（选填）</label>
          <input id="cfgFeishu" type="text" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." />
        </div>
        <div>
          <label>钉钉群机器人 Webhook（选填，安全关键词填：阿狼）</label>
          <input id="cfgDingtalk" type="text" placeholder="https://oapi.dingtalk.com/robot/send?access_token=..." />
        </div>
        <div>
          <label>企业微信群机器人 Webhook（选填）</label>
          <input id="cfgWecom" type="text" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." />
        </div>
      </div>
      <div class="actions">
        <button class="primary" onclick="saveConfig()">💾 保存推送设置</button>
        <button class="blue" onclick="saveAndTestNotify()">💾 保存并发送测试推送</button>
      </div>
    </div>

    <!-- Tab 4: 日志 -->
    <div id="panel-logs" class="panel card">
      <div id="logBox" class="log-box"></div>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>

<script>
let currentFilter = 'all';
let currentTab = 'feed';
let crowdFilter = 'all';
let crowdData = { posts: [], summary: {}, watch_authors: [], watch_author_names: {}, high_score_threshold: 8, primary_author_id: 150058 };
let sentinelData = { config: {}, snapshot: {}, ai_summary: {} };
let isRunning = false;
let pollTimer = null;
let loadedWindowsToast = false;

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3200);
}

function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function safeHttpUrl(u) {
  const s = String(u || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

function toggleSecret(id) {
  const el = document.getElementById(id);
  el.type = el.type === 'password' ? 'text' : 'password';
}

function switchTab(name, btn) {
  currentTab = name;
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('panel-' + name).classList.add('active');
  btn.classList.add('active');
  if (name === 'crowd') loadCrowd();
  if (name === 'sentinel') loadSentinel();
}

function setCrowdFilter(f) {
  crowdFilter = f;
  ['All', 'Hot', 'Watch', 'Long'].forEach(k => {
    const id = 'cflt' + k;
    const el = document.getElementById(id);
    if (el) el.className = (k.toLowerCase() === f) ? 'blue' : '';
  });
  renderCrowd();
}

function setFilter(f) {
  currentFilter = f;
  document.getElementById('fltAll').className = f === 'all' ? 'blue' : '';
  document.getElementById('fltMarket').className = f === 'market' ? 'blue' : '';
  refreshAll();
}

async function api(path, method = 'GET', body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
  const data = await resp.json().catch(() => ({ ok: false, message: '响应解析失败' }));
  if (resp.status === 401) {
    showLogin();
    throw new Error('AUTH_REQUIRED');
  }
  return data;
}

function showLogin() {
  clearInterval(pollTimer);
  document.getElementById('appView').style.display = 'none';
  document.getElementById('loginView').style.display = 'block';
}

function showApp() {
  document.getElementById('loginView').style.display = 'none';
  document.getElementById('appView').style.display = 'block';
  loadConfig();
  refreshAll();
  clearInterval(pollTimer);
  pollTimer = setInterval(refreshAll, 8000);
}

async function doLogin() {
  const pw = document.getElementById('loginPw').value;
  const errEl = document.getElementById('loginErr');
  errEl.style.display = 'none';
  const res = await api('/api/login', 'POST', { password: pw });
  if (res.ok) {
    document.getElementById('loginPw').value = '';
    showApp();
  } else {
    errEl.textContent = res.message || '登录失败';
    errEl.style.display = 'block';
  }
}

async function doLogout() {
  await api('/api/logout', 'POST');
  showLogin();
}

async function loadConfig() {
  try {
    const res = await api('/api/config');
    if (!res.ok) return;
    const c = res.config;
    document.getElementById('cfgUid').value = c.nga_uid || '';
    document.getElementById('cfgCid').value = c.nga_cid || '';
    document.getElementById('cfgTid').value = c.tid;
    document.getElementById('cfgAuthor').value = c.author_id;
    document.getElementById('cfgTradeMin').value = c.polling.trading_interval_min_sec;
    document.getElementById('cfgTradeMax').value = c.polling.trading_interval_max_sec;
    document.getElementById('cfgBurstMin').value = c.polling.burst_interval_min_sec;
    document.getElementById('cfgBurstMax').value = c.polling.burst_interval_max_sec;
    document.getElementById('cfgBurstDur').value = c.polling.burst_duration_sec;
    document.getElementById('cfgOffMin').value = c.polling.off_hours_interval_min_sec;
    document.getElementById('cfgOffMax').value = c.polling.off_hours_interval_max_sec;
    document.getElementById('cfgMuteChat').checked = !!c.mute_chat_push;
    document.getElementById('cfgAutoStart').checked = !!c.web.auto_start;
    document.getElementById('cfgUrgentKws').value = (c.urgent_keywords || []).join(',');
    const f = c.features || {};
    document.getElementById('cfgAttachQuote').checked = f.attach_market_quote !== false;
    document.getElementById('cfgDetectEdits').checked = f.detect_edits !== false;
    document.getElementById('cfgCheckThread').checked = f.check_new_thread !== false;
    document.getElementById('cfgQuoteCodes').value = (f.market_quote_codes || ['sh000688', 'sh588170']).join(',');
    document.getElementById('cfgBatchMerge').value = f.batch_merge_threshold ?? 3;
    document.getElementById('cfgErrAlert').value = f.error_alert_threshold ?? 3;
    document.getElementById('cfgThreadInt').value = f.new_thread_interval_min ?? 30;
    const cr = c.crowd || {};
    document.getElementById('cfgCrowdEnabled').checked = cr.enabled !== false;
    document.getElementById('cfgCrowdInt').value = cr.poll_interval_sec ?? 90;
    document.getElementById('cfgCrowdPages').value = cr.fetch_pages ?? 2;
    document.getElementById('cfgCrowdHot').value = cr.high_score_threshold ?? 18;
    document.getElementById('cfgCrowdMinChars').value = cr.high_score_min_chars ?? 45;
    document.getElementById('cfgCrowdWatch').value = (cr.watch_authors || []).join(',');
    document.getElementById('cfgCrowdDigestTimes').value = (cr.digest_times || ['09:50', '11:32', '14:10', '15:08']).join(',');
    document.getElementById('cfgCrowdPushWatch').checked = cr.push_watch_authors !== false;
    document.getElementById('cfgCrowdPushHot').checked = cr.push_high_score !== false;
    document.getElementById('cfgCrowdReqMarket').checked = cr.high_score_require_market !== false;
    document.getElementById('cfgCrowdDigest').checked = cr.digest_enabled !== false;
    const ai = c.ai || {};
    document.getElementById('cfgAiEnabled').checked = !!ai.enabled;
    document.getElementById('cfgAiDigest').checked = ai.use_in_digest !== false;
    document.getElementById('cfgAiBaseUrl').value = ai.base_url || 'https://api.deepseek.com/v1';
    document.getElementById('cfgAiKey').value = ai.api_key || '';
    document.getElementById('cfgAiModel').value = ai.model || 'deepseek-chat';
    document.getElementById('cfgAiPrompt').value = ai.custom_prompt || '';
    loadedWindowsToast = !!c.notify.windows_toast;
    document.getElementById('cfgBark').value = c.notify.bark_url || '';
    document.getElementById('cfgBarkSound').value = c.notify.bark_urgent_sound || '';
    document.getElementById('cfgFeishu').value = c.notify.feishu_webhook || '';
    document.getElementById('cfgDingtalk').value = c.notify.dingtalk_webhook || '';
    document.getElementById('cfgWecom').value = c.notify.wecom_webhook || '';
    document.getElementById('cfgPushplus').value = c.notify.pushplus_token || '';
    document.getElementById('cfgServerchan').value = c.notify.serverchan_sendkey || '';
  } catch (e) {}
}

function collectConfigPayload() {
  return {
    nga_uid: document.getElementById('cfgUid').value.trim(),
    nga_cid: document.getElementById('cfgCid').value.trim(),
    tid: Number(document.getElementById('cfgTid').value),
    author_id: Number(document.getElementById('cfgAuthor').value),
    mute_chat_push: document.getElementById('cfgMuteChat').checked,
    urgent_keywords: document.getElementById('cfgUrgentKws').value.trim(),
    polling: {
      trading_interval_min_sec: Number(document.getElementById('cfgTradeMin').value),
      trading_interval_max_sec: Number(document.getElementById('cfgTradeMax').value),
      burst_interval_min_sec: Number(document.getElementById('cfgBurstMin').value),
      burst_interval_max_sec: Number(document.getElementById('cfgBurstMax').value),
      burst_duration_sec: Number(document.getElementById('cfgBurstDur').value),
      off_hours_interval_min_sec: Number(document.getElementById('cfgOffMin').value),
      off_hours_interval_max_sec: Number(document.getElementById('cfgOffMax').value),
    },
    notify: {
      windows_toast: loadedWindowsToast,
      bark_url: document.getElementById('cfgBark').value.trim(),
      bark_urgent_sound: document.getElementById('cfgBarkSound').value.trim(),
      feishu_webhook: document.getElementById('cfgFeishu').value.trim(),
      dingtalk_webhook: document.getElementById('cfgDingtalk').value.trim(),
      wecom_webhook: document.getElementById('cfgWecom').value.trim(),
      pushplus_token: document.getElementById('cfgPushplus').value.trim(),
      serverchan_sendkey: document.getElementById('cfgServerchan').value.trim(),
    },
    features: {
      attach_market_quote: document.getElementById('cfgAttachQuote').checked,
      market_quote_codes: document.getElementById('cfgQuoteCodes').value.trim(),
      detect_edits: document.getElementById('cfgDetectEdits').checked,
      check_new_thread: document.getElementById('cfgCheckThread').checked,
      new_thread_interval_min: Number(document.getElementById('cfgThreadInt').value),
      batch_merge_threshold: Number(document.getElementById('cfgBatchMerge').value),
      error_alert_threshold: Number(document.getElementById('cfgErrAlert').value),
    },
    crowd: {
      enabled: document.getElementById('cfgCrowdEnabled').checked,
      poll_interval_sec: Number(document.getElementById('cfgCrowdInt').value),
      fetch_pages: Number(document.getElementById('cfgCrowdPages').value),
      high_score_threshold: Number(document.getElementById('cfgCrowdHot').value),
      high_score_min_chars: Number(document.getElementById('cfgCrowdMinChars').value),
      watch_authors: document.getElementById('cfgCrowdWatch').value.trim(),
      digest_times: document.getElementById('cfgCrowdDigestTimes').value.trim(),
      push_watch_authors: document.getElementById('cfgCrowdPushWatch').checked,
      push_high_score: document.getElementById('cfgCrowdPushHot').checked,
      high_score_require_market: document.getElementById('cfgCrowdReqMarket').checked,
      digest_enabled: document.getElementById('cfgCrowdDigest').checked,
    },
    ai: {
      enabled: document.getElementById('cfgAiEnabled').checked,
      use_in_digest: document.getElementById('cfgAiDigest').checked,
      base_url: document.getElementById('cfgAiBaseUrl').value.trim(),
      api_key: document.getElementById('cfgAiKey').value.trim(),
      model: document.getElementById('cfgAiModel').value.trim(),
      custom_prompt: document.getElementById('cfgAiPrompt').value.trim(),
    },
    web: {
      auto_start: document.getElementById('cfgAutoStart').checked,
      new_password: document.getElementById('cfgNewPw').value.trim(),
    },
  };
}

async function saveConfig() {
  const res = await api('/api/config', 'POST', collectConfigPayload());
  toast(res.message || (res.ok ? '已保存' : '保存失败'));
  if (res.ok) {
    document.getElementById('cfgNewPw').value = '';
    refreshAll();
  }
  return res.ok;
}

async function saveAndTestNotify() {
  const ok = await saveConfig();
  if (ok) await testNotify();
}

async function toggleMonitor() {
  const res = await api(isRunning ? '/api/stop' : '/api/start', 'POST');
  toast(res.message);
  refreshAll();
}

async function checkNow() {
  toast('正在向 NGA 检查新发言...');
  const res = await api('/api/check-now', 'POST');
  toast(res.message);
  refreshAll();
}

async function previewLatest() {
  toast('正在拉取最新发言...');
  const res = await api('/api/preview', 'POST');
  toast(res.message);
  refreshAll();
}

async function testNotify() {
  const res = await api('/api/test-notify', 'POST');
  toast(res.message);
  refreshAll();
}

async function loadCrowd() {
  try {
    const res = await api('/api/crowd');
    if (res.ok && res.crowd) {
      crowdData = res.crowd;
      renderCrowd();
    }
  } catch (e) {}
}

async function refreshCrowdNow() {
  toast('正在抓取全楼最新回复与赞数...');
  const res = await api('/api/crowd/refresh', 'POST');
  toast(res.message || (res.ok ? '全楼已刷新' : '刷新失败'));
  if (res.ok && res.crowd) {
    crowdData = res.crowd;
    renderCrowd();
  }
}

async function runAiSummary(push) {
  toast(push ? '正在生成 AI 融合参谋并推手机...' : '正在调用 AI 分析全楼与当前盘面...');
  const res = await api('/api/crowd/ai-summary', 'POST', { push: !!push });
  toast(res.message || (res.ok ? 'AI 解读完成' : 'AI 调用失败'));
  if (res.ok && res.crowd) {
    crowdData = res.crowd;
    renderCrowd();
    if (currentTab === 'sentinel') loadSentinel();
  }
}

async function loadSentinel(fillForm = true) {
  try {
    const res = await api('/api/sentinel');
    if (res.ok && res.sentinel) {
      sentinelData = res.sentinel;
      renderSentinel(fillForm);
    }
  } catch (e) {}
}

async function refreshSentinelNow() {
  toast('正在扫描实时盘面与计算均线/BOLL...');
  const res = await api('/api/sentinel/refresh', 'POST');
  toast(res.message || (res.ok ? '盘面已刷新' : '扫描失败'));
  if (res.ok && res.sentinel) {
    sentinelData = res.sentinel;
    renderSentinel(true);
  }
}

async function runNightlyReview(push) {
  toast(push ? '正在调用 AI 生成今晚复盘剧本并推手机...' : '正在调用 AI 生成今晚复盘与明日条件单剧本...');
  const res = await api('/api/sentinel/nightly-review', 'POST', { push: !!push });
  toast(res.message || (res.ok ? '复盘剧本已生成' : '生成失败'));
  if (res.ok && res.sentinel) {
    sentinelData = res.sentinel;
    renderSentinel(false);
  }
}

async function runScreenerNow(push) {
  toast(push ? '正在全市场扫描缩量双跌停并推手机...' : '正在全市场扫描缩量双跌停六条焚决...');
  const res = await api('/api/sentinel/screener', 'POST', { push: !!push });
  toast(res.message || (res.ok ? '筛选完成' : '筛选失败'));
  if (res.ok && res.sentinel) {
    sentinelData = res.sentinel;
    renderSentinel(false);
  }
}

function quickAskAi(q) {
  document.getElementById('sentAskInput').value = q;
  askSentinelAi();
}

async function askSentinelAi() {
  const inp = document.getElementById('sentAskInput');
  const q = inp.value.trim();
  if (!q) { toast('请先输入问题'); return; }
  document.getElementById('sentAskMeta').textContent = 'AI 思考分析中...';
  const res = await api('/api/sentinel/ask', 'POST', { question: q });
  toast(res.message || (res.ok ? 'AI 已回复' : '请求失败'));
  if (res.ok && res.reply) {
    document.getElementById('sentAskMeta').textContent = `${res.reply.model || ''} | ${res.reply.asked_at || ''}`;
    document.getElementById('sentAskResp').textContent = res.reply.answer || '';
    loadSentinel(false);
  } else {
    document.getElementById('sentAskMeta').textContent = '';
  }
}

async function saveSentinelConfig() {
  const payload = {
    enabled: document.getElementById('sCfgEnabled').checked,
    enable_volume_fade: document.getElementById('sCfgFade').checked,
    enable_ma55_alerts: document.getElementById('sCfgMa55').checked,
    enable_t_window_alerts: document.getElementById('sCfgTWindow').checked,
    enable_profit_guard_alert: document.getElementById('sCfgProfitGuard').checked,
    enable_dive_warning: document.getElementById('sCfgDive').checked,
    enable_ai_alert_brief: document.getElementById('sCfgAiAlert').checked,
    push_alerts: document.getElementById('sCfgPush').checked,
    nightly_review_enabled: document.getElementById('sCfgNightlyEnabled').checked,
    nightly_review_push: document.getElementById('sCfgNightlyPush').checked,
    screener_enabled: document.getElementById('sCfgScreenEnabled').checked,
    screener_push: document.getElementById('sCfgScreenPush').checked,
    screener_time: document.getElementById('sCfgScreenTime').value.trim(),
    symbol: document.getElementById('sCfgSymbol').value.trim(),
    position_shares: Number(document.getElementById('sCfgShares').value),
    cost_price: Number(document.getElementById('sCfgCost').value),
    cash_available: Number(document.getElementById('sCfgCash').value),
    box_low: Number(document.getElementById('sCfgBoxLow').value),
    box_high: Number(document.getElementById('sCfgBoxHigh').value),
    stop_loss: Number(document.getElementById('sCfgStop').value),
    b_confirm_level: Number(document.getElementById('sCfgBLevel').value),
    index_support: Number(document.getElementById('sCfgIdxSup').value),
    gauge_shrink_yi: Number(document.getElementById('sCfgGaugeShrink').value),
    gauge_pullback_pct: Number(document.getElementById('sCfgGaugePb').value),
    surge_pct_5m: Number(document.getElementById('sCfgSurge').value),
    poll_interval_sec: Number(document.getElementById('sCfgInt').value),
    nightly_review_time: document.getElementById('sCfgNightlyTime').value.trim(),
    nightly_review_days: Number(document.getElementById('sCfgNightlyDays').value),
    nightly_review_model: document.getElementById('sCfgNightlyModel').value.trim(),
    extra_holdings: document.getElementById('sCfgExtra').value,
    core_premises: document.getElementById('sCfgPremises').value,
  };
  const res = await api('/api/sentinel/config', 'POST', payload);
  toast(res.message || (res.ok ? '已保存' : '保存失败'));
  if (res.ok && res.sentinel) {
    sentinelData = res.sentinel;
    renderSentinel(true);
  }
}

function renderSentinel(fillForm = false) {
  const sc = sentinelData.config || {};
  const scc = sentinelData.screener_config || {};
  const snap = sentinelData.snapshot || {};
  const aiSum = sentinelData.ai_summary || {};
  const nightly = sentinelData.nightly_review || {};
  const scr = sentinelData.screener || {};
  if (fillForm) {
    document.getElementById('sCfgEnabled').checked = sc.enabled !== false;
    document.getElementById('sCfgFade').checked = sc.enable_volume_fade !== false;
    document.getElementById('sCfgMa55').checked = sc.enable_ma55_alerts !== false;
    document.getElementById('sCfgTWindow').checked = sc.enable_t_window_alerts !== false;
    document.getElementById('sCfgProfitGuard').checked = sc.enable_profit_guard_alert !== false;
    document.getElementById('sCfgDive').checked = sc.enable_dive_warning !== false;
    document.getElementById('sCfgAiAlert').checked = sc.enable_ai_alert_brief !== false;
    document.getElementById('sCfgPush').checked = sc.push_alerts !== false;
    document.getElementById('sCfgNightlyEnabled').checked = sc.nightly_review_enabled !== false;
    document.getElementById('sCfgNightlyPush').checked = sc.nightly_review_push !== false;
    document.getElementById('sCfgScreenEnabled').checked = scc.enabled !== false;
    document.getElementById('sCfgScreenPush').checked = scc.push !== false;
    document.getElementById('sCfgScreenTime').value = scc.run_time || '20:05';
    document.getElementById('sCfgSymbol').value = sc.symbol || 'sh588170';
    document.getElementById('sCfgShares').value = sc.position_shares ?? 105100;
    document.getElementById('sCfgCost').value = sc.cost_price ?? 0.8015;
    document.getElementById('sCfgCash').value = sc.cash_available ?? 22256.70;
    document.getElementById('sCfgBoxLow').value = sc.box_low ?? 0.766;
    document.getElementById('sCfgBoxHigh').value = sc.box_high ?? 0.831;
    document.getElementById('sCfgStop').value = sc.stop_loss ?? 0.753;
    document.getElementById('sCfgBLevel').value = sc.b_confirm_level ?? 3700;
    document.getElementById('sCfgIdxSup').value = sc.index_support ?? 3600;
    document.getElementById('sCfgGaugeShrink').value = sc.gauge_shrink_yi ?? 135;
    document.getElementById('sCfgGaugePb').value = sc.gauge_pullback_pct ?? 3.0;
    document.getElementById('sCfgSurge').value = sc.surge_pct_5m ?? 1.5;
    document.getElementById('sCfgInt').value = sc.poll_interval_sec ?? 60;
    document.getElementById('sCfgNightlyTime').value = sc.nightly_review_time || '20:30';
    document.getElementById('sCfgNightlyDays').value = sc.nightly_review_days ?? 5;
    document.getElementById('sCfgNightlyModel').value = sc.nightly_review_model || '';
    const extrasCfg = Array.isArray(sc.extra_holdings) ? sc.extra_holdings : [];
    document.getElementById('sCfgExtra').value = extrasCfg
      .map(x => `${x.code || ''},${x.name || ''},${x.shares || 0},${x.cost_price ?? 0}`)
      .join('\n');
    document.getElementById('sCfgPremises').value = sc.core_premises || '';
  }

  document.getElementById('sentUpdated').textContent = snap.updated_at ? `更新 ${snap.updated_at}` : '等待首次扫描';
  const mv = snap.market_volume || {};
  const ecoS = (scr && scr.sentiment) ? scr.sentiment : {};
  const ecoBits = [];
  if (mv.total_amount_yi) {
    let s = `两市成交 ${Number(mv.total_amount_yi).toFixed(0)}亿`;
    if (mv.delta_pct !== null && mv.delta_pct !== undefined) s += ` (较昨${Number(mv.delta_pct) >= 0 ? '+' : ''}${Number(mv.delta_pct).toFixed(1)}%)`;
    if (mv.est_full_yi) s += ` 预估${Number(mv.est_full_yi).toFixed(0)}亿`;
    if (mv.vol_trend_label) s += ` [${mv.vol_trend_label}]`;
    ecoBits.push(s);
  }
  if (ecoS.summary) ecoBits.push(ecoS.summary);
  document.getElementById('sentEcoBar').textContent = ecoBits.join('  |  ');
  const sym = snap.symbol || {};
  const tech = snap.technicals || {};
  const pos = snap.position || {};
  const tgt = snap.targets || {};
  const idx = snap.index || {};
  const kc = snap.kc50 || {};
  const gauge = snap.gauge || {};
  const weights = snap.weights || [];

  const price = Number(sym.price || 0);
  const chg = Number(sym.chg_pct || 0);
  const chgCls = chg > 0 ? 'up-color' : (chg < 0 ? 'dn-color' : '');
  const pnl = Number(pos.pnl || 0);
  const pnlCls = pnl > 0 ? 'up-color' : (pnl < 0 ? 'dn-color' : '');

  const extras = snap.extra_holdings || [];
  const extraKpiHtml = extras.map(eh => {
    const ep = Number(eh.price || 0);
    const ec = Number(eh.chg_pct || 0);
    const epnl = Number(eh.pnl || 0);
    const ecCls = ec > 0 ? 'up-color' : (ec < 0 ? 'dn-color' : '');
    const epnlCls = epnl > 0 ? 'up-color' : (epnl < 0 ? 'dn-color' : '');
    return `
      <div class="kpi-box">
        <div class="kpi-label">辅仓：${esc(eh.name || eh.short_code || eh.code)} (${esc(eh.short_code || eh.code)})</div>
        <div class="kpi-val ${ecCls}">${ep > 0 ? ep.toFixed(2) : '--'} <span style="font-size:13px;">(${ec >= 0 ? '+' : ''}${ec.toFixed(2)}%)</span></div>
        <div class="kpi-sub">${Number(eh.shares || 0)}股 成本${Number(eh.cost_price || 0).toFixed(2)} | <span class="${epnlCls}">${epnl >= 0 ? '+' : ''}${epnl.toFixed(1)}元</span></div>
      </div>
    `;
  }).join('');

  document.getElementById('sentKpis').innerHTML = price > 0 ? `
    <div class="kpi-box">
      <div class="kpi-label">${esc(sym.name || sc.symbol_name || '主标的')} (${esc(sym.short_code || '')})</div>
      <div class="kpi-val ${chgCls}">${price.toFixed(3)} <span style="font-size:13px;">(${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%)</span></div>
      <div class="kpi-sub">日内 ${Number(sym.low || 0).toFixed(3)} ~ ${Number(sym.high || 0).toFixed(3)}</div>
    </div>
    <div class="kpi-box">
      <div class="kpi-label">成交额 / 预估全天</div>
      <div class="kpi-val">${Number(sym.amount_yi || 0).toFixed(1)} 亿</div>
      <div class="kpi-sub">预估 ${Number(sym.est_amount_yi || 0).toFixed(1)} 亿 | 换手 ${Number(sym.turnover || 0).toFixed(2)}%</div>
    </div>
    <div class="kpi-box">
      <div class="kpi-label">主仓与总仓位</div>
      <div class="kpi-val">${Number(pos.shares || 0)} 份</div>
      <div class="kpi-sub">成本 ${Number(pos.cost_price || 0).toFixed(4)} | 现金 ${Number(pos.cash || 0).toFixed(0)} 元 (总仓位 ${Number(pos.pos_pct || 0).toFixed(1)}%)</div>
    </div>
    <div class="kpi-box">
      <div class="kpi-label">实时持仓盈亏</div>
      <div class="kpi-val ${pnlCls}">${pnl >= 0 ? '+' : ''}${pnl.toFixed(2)} 元</div>
      <div class="kpi-sub">主仓 ${Number(pos.pnl_pct || 0) >= 0 ? '+' : ''}${Number(pos.pnl_pct || 0).toFixed(2)}%${extras.length ? ` | 含辅仓 ${Number(pos.total_pnl ?? pnl) >= 0 ? '+' : ''}${Number(pos.total_pnl ?? pnl).toFixed(1)}元` : ''}</div>
    </div>
    ${extraKpiHtml}
  ` : '<div class="kpi-box"><div class="kpi-label">暂无行情</div><div class="kpi-sub">点击右上角“立即扫描盘面”</div></div>';

  const stop = Number(tgt.stop_loss || sc.stop_loss || 0.753);
  const bLow = Number(tgt.box_low || sc.box_low || 0.766);
  const bHigh = Number(tgt.box_high || sc.box_high || 0.831);
  const bollUp = Number(tech.boll_upper || 0);
  const bollLo = Number(tech.boll_lower || 0);
  const loAnchor = Math.min(stop || 999, bLow || 999, bollLo > 0 ? bollLo : 999);
  const hiAnchor = Math.max(bHigh || 0, bollUp || 0);
  const minBar = loAnchor < 900 ? loAnchor * 0.99 : 0.72;
  const maxBar = hiAnchor > 0 ? hiAnchor * 1.01 : 0.88;
  const span = Math.max(0.01, maxBar - minBar);
  const pctOf = v => Math.max(0, Math.min(100, ((v - minBar) / span) * 100));
  if (price > 0) {
    const zLeft = pctOf(bLow);
    const zRight = pctOf(bHigh);
    document.getElementById('sentRangeBox').style.left = zLeft.toFixed(1) + '%';
    document.getElementById('sentRangeBox').style.width = Math.max(4, zRight - zLeft).toFixed(1) + '%';
    document.getElementById('sentRangeDot').style.left = pctOf(price).toFixed(1) + '%';
    const bPos = tech.boll_pos_pct !== null && tech.boll_pos_pct !== undefined ? `${tech.boll_pos_pct}%` : '--';
    document.getElementById('sentRangeHint').textContent = `BOLL 位置 ${bPos} | 箱体 ${bLow.toFixed(3)} ~ ${bHigh.toFixed(3)}`;
    const m15Sym = (snap.ma55 && snap.ma55.symbol && snap.ma55.symbol.m15) ? snap.ma55.symbol.m15 : {};
    const m60Sym = (snap.ma55 && snap.ma55.symbol && snap.ma55.symbol.m60) ? snap.ma55.symbol.m60 : {};
    let m55Txt = '';
    if (Number(m15Sym.ma55 || 0) > 0) {
      const m20s = Number(m15Sym.ma20 || 0) > 0 ? `20=${Number(m15Sym.ma20).toFixed(3)} / ` : '';
      const vr = (m15Sym.vol_ratio !== null && m15Sym.vol_ratio !== undefined) ? ` 量${m15Sym.vol_ratio}x` : '';
      const sig = m15Sym.signal_label ? ` [${esc(m15Sym.signal_label)}]` : '';
      const m233s = Number(m15Sym.ma233 || 0) > 0 ? ` / 233=${Number(m15Sym.ma233).toFixed(3)}` : '';
      m55Txt = `<span>兰斯洛t 15m：${m20s}55=${Number(m15Sym.ma55).toFixed(3)}${vr}${sig}${m233s}` +
        (Number(m60Sym.ma55 || 0) > 0 ? ` | 60m55=${Number(m60Sym.ma55).toFixed(3)}` : '') + `</span>`;
    }
    const ma144Txt = Number(tech.ma144 || 0) > 0 ? ` / MA144 ${Number(tech.ma144).toFixed(3)}` : '';
    document.getElementById('sentTechLabels').innerHTML =
      `<span>止损 ${stop.toFixed(3)}</span>` +
      `<span>MA5 ${Number(tech.ma5 || 0).toFixed(3)} / MA13 ${Number(tech.ma13 || 0).toFixed(3)} / MA60 ${Number(tech.ma60 || 0).toFixed(3)}${ma144Txt}</span>` +
      m55Txt +
      `<span>BOLL ${bollLo.toFixed(3)} / ${Number(tech.boll_mid || 0).toFixed(3)} / ${bollUp.toFixed(3)}</span>`;
  }

  const m15Idx = (snap.ma55 && snap.ma55.index && snap.ma55.index.m15) ? snap.ma55.index.m15 : {};
  const m60Idx = (snap.ma55 && snap.ma55.index && snap.ma55.index.m60) ? snap.ma55.index.m60 : {};
  const idx55Sub = Number(m15Idx.ma55 || 0) > 0
    ? ` | 15m55 ${Number(m15Idx.ma55).toFixed(2)}` + (Number(m60Idx.ma55 || 0) > 0 ? ` / 60m55 ${Number(m60Idx.ma55).toFixed(2)}` : '')
    : '';
  const idxChg = Number(idx.chg_pct || 0);
  const gChg = Number(gauge.chg_pct || 0);
  const wHtml = weights.map(w => {
    const wc = Number(w.chg_pct || 0);
    return `<span class="${wc > 0 ? 'up-color' : (wc < 0 ? 'dn-color' : '')}">${esc(w.name)} ${wc >= 0 ? '+' : ''}${wc.toFixed(2)}%</span>`;
  }).join(' · ');
  document.getElementById('sentGauges').innerHTML = idx.price ? `
    <div class="kpi-box">
      <div class="kpi-label">上证指数 (${Number(tgt.b_confirm_level || 3700).toFixed(0)} 确认)</div>
      <div class="kpi-val ${idxChg > 0 ? 'up-color' : (idxChg < 0 ? 'dn-color' : '')}">${Number(idx.price).toFixed(2)} (${idxChg >= 0 ? '+' : ''}${idxChg.toFixed(2)}%)</div>
      <div class="kpi-sub">站稳 3700：${idx.consec_above_days || 0} / 3 天 | 科创50 ${Number(kc.chg_pct || 0) >= 0 ? '+' : ''}${Number(kc.chg_pct || 0).toFixed(2)}%${idx55Sub}</div>
    </div>
    <div class="kpi-box">
      <div class="kpi-label">风向标：${esc(gauge.name || sc.gauge_name || '中际旭创')}</div>
      <div class="kpi-val ${gChg > 0 ? 'up-color' : (gChg < 0 ? 'dn-color' : '')}">${Number(gauge.price || 0).toFixed(2)} (${gChg >= 0 ? '+' : ''}${gChg.toFixed(2)}%)</div>
      <div class="kpi-sub">预估 ${Number(gauge.est_amount_yi || 0).toFixed(1)} 亿 | 日高回撤 ${Number(gauge.pullback_from_high_pct || 0).toFixed(2)}%</div>
    </div>
    <div class="kpi-box">
      <div class="kpi-label">半导体核心权重</div>
      <div class="kpi-sub" style="margin-top:6px; font-size:13px; color:#e2e8f0;">${wHtml || '--'}</div>
    </div>
  ` : '';

  const reg = snap.regime || {};
  const swp = snap.swing_protection || {};
  const tSig = snap.intraday_t || {};
  const stratEl = document.getElementById('sentStrategyGrid');
  if (stratEl) {
    const cards = [];
    if (reg.effective_state) {
      const stCls = reg.effective_state === 'UPTREND' ? 'up-color' : (reg.effective_state === 'RISK' ? 'dn-color' : '');
      const ma144Info = reg.ma144 ? `上证 MA144=${Number(reg.ma144).toFixed(1)} (${Number(reg.ma144_dist_pct || 0) >= 0 ? '+' : ''}${Number(reg.ma144_dist_pct || 0).toFixed(2)}%)` : 'MA144 样本不足';
      cards.push(`
        <div class="kpi-box">
          <div class="kpi-label">🐺 阿狼主体系 · 三层权限链</div>
          <div class="kpi-val ${stCls}">${esc(reg.effective_state)} · ${esc(reg.state_label || '')}</div>
          <div class="kpi-sub">仓位上限：${esc(reg.position_cap || '')}<br/>阶段：${esc(reg.stage || '')} | ${esc(ma144Info)}</div>
        </div>
      `);
    }
    if (tSig.window_label) {
      const rls = Array.isArray(tSig.forbid_redlines) ? tSig.forbid_redlines : [];
      const als = Array.isArray(tSig.allow_signals) ? tSig.allow_signals : [];
      const tCls = rls.length || tSig.low_open_gap_fail_sell ? 'dn-color' : (als.length ? 'up-color' : '');
      const extraWarn = [
        rls.length ? `禁买：${rls.map(r => r.label).join('、')}` : '',
        als.length ? `信号：${als.map(a => a.label).join('、')}` : '',
        tSig.low_open_gap_fail_sell ? '⚠️低开3×15m未过缺口卖点' : '',
        tSig.chase_5pct_redline ? '⚠️+5%禁追红线' : '',
      ].filter(Boolean).join(' | ');
      cards.push(`
        <div class="kpi-box">
          <div class="kpi-label">⚡ 阿狼 15m 做T盘口 · ${esc(tSig.window_label)}</div>
          <div class="kpi-val ${tCls}" style="font-size:15px;">${esc(tSig.t_permission || '--')}</div>
          <div class="kpi-sub">${esc(tSig.yellow_white_label || '')}<br/>${esc(tSig.gap_note || '')}${extraWarn ? '<br/>' + esc(extraWarn) : ''}</div>
        </div>
      `);
    }
    if (swp.f382) {
      const rub = swp.rubbing_line || {};
      const rubTxt = rub.triggered ? `<br/>揉搓线：${esc(rub.detail || rub.label)}` : '';
      const guardTxt = swp.ma5_profit_breached ? ' | ⚠️盈利跌破MA5' : '';
      cards.push(`
        <div class="kpi-box">
          <div class="kpi-label">📐 斐波那契 / 13日止损 / 揉搓线</div>
          <div class="kpi-val" style="font-size:15px;">0.382=${Number(swp.f382).toFixed(3)} · 0.618=${Number(swp.f618 || 0).toFixed(3)}</div>
          <div class="kpi-sub">${esc(swp.fib_zone || '')}${guardTxt}<br/>13日破底止损 ${Number(swp.stop_13d_price || 0).toFixed(3)} | 日/周通道 ${Number(swp.day_channel_stop || 0).toFixed(3)}/${Number(swp.week_channel_stop || 0).toFixed(3)}${rubTxt}</div>
        </div>
      `);
    }
    stratEl.innerHTML = cards.join('');
  }

  const sAiCard = document.getElementById('sentAiCard');
  if (aiSum && aiSum.content) {
    sAiCard.style.display = 'block';
    document.getElementById('sentAiMeta').textContent = `${aiSum.slot || ''} | ${aiSum.model || ''} | ${aiSum.generated_at || ''}`;
    document.getElementById('sentAiBody').textContent = aiSum.content;
  } else {
    sAiCard.style.display = 'none';
  }

  const sNightlyCard = document.getElementById('sentNightlyCard');
  if (nightly && nightly.content) {
    sNightlyCard.style.display = 'block';
    document.getElementById('sentNightlyMeta').textContent =
      `${nightly.date || ''} | ${nightly.model || ''} | 阿狼近${nightly.days || 5}日 ${nightly.alang_count || 0}条 | ${nightly.generated_at || ''}`;
    document.getElementById('sentNightlyBody').textContent = nightly.content;
  } else {
    sNightlyCard.style.display = 'block';
    document.getElementById('sentNightlyMeta').textContent = `自动计划：工作日 ${sc.nightly_review_time || '20:30'}`;
    document.getElementById('sentNightlyBody').textContent = '暂无晚间复盘剧本，点击右上角“🌙 生成今晚复盘剧本”可立即生成。';
  }

  const sScrMeta = document.getElementById('sentScreenerMeta');
  const sScrBody = document.getElementById('sentScreenerBody');
  if (scr && scr.report_text) {
    sScrMeta.textContent = `${scr.date || ''} | 跌停池 ${scr.pool_total || 0}只 | 入围 ${(scr.candidates || []).length}只 | ${scr.generated_at || ''}`;
    sScrBody.textContent = scr.report_text;
  } else {
    sScrMeta.textContent = `自动计划：工作日 ${scc.run_time || '20:05'}`;
    sScrBody.textContent = '暂无筛选结果，点击右上角“🎯 跑双跌停筛选”可立即扫全市场跌停池。';
  }

  const alEl = document.getElementById('sentAlerts');
  const alerts = snap.alerts_today || [];
  alEl.innerHTML = alerts.length
    ? alerts.slice().reverse().map(a => `<div class="alert-item"><strong>${esc(a.time || '')} ${esc(a.title || '')}</strong><div class="hint" style="white-space:pre-wrap;">${esc(a.body || '')}</div></div>`).join('')
    : '<p class="hint">今日暂无触发记录（仅交易时段 09:32–14:58 自动检测并推送，同规则不重复刷屏）。</p>';
}

async function toggleWatchAuthor(uid, name) {
  const res = await api('/api/crowd/watch-author', 'POST', { author_id: uid, author_name: name });
  toast(res.message || (res.ok ? '已更新副观察名单' : '操作失败'));
  if (res.ok && res.crowd) {
    crowdData = res.crowd;
    renderCrowd();
    loadConfig();
  }
}

function applyTopicSearch(topic) {
  const kw = String(topic || '').split('/')[0];
  document.getElementById('crowdSearch').value = kw;
  renderCrowd();
}

function renderCrowd() {
  const s = crowdData.summary || {};
  const sent = s.sentiment || {};
  const hotTh = Math.max(2, Number(crowdData.high_score_threshold || 8));
  document.getElementById('crowdMeta').textContent =
    s.total_count ? `近 ${s.total_count} 条楼友发言 / ${s.unique_authors || 0} 人 | 更新 ${s.updated_at || '--'}` : '尚未抓取';
  if (s.total_count) {
    document.getElementById('crowdSentRow').textContent =
      `情绪温度：${sent.label || '观望'}（红/乐观 ${sent.bull_pct ?? 50}% vs 绿/谨慎 ${sent.bear_pct ?? 50}%）`;
    document.getElementById('sentBullBar').style.width = `${sent.bull_pct ?? 50}%`;
    document.getElementById('sentBearBar').style.width = `${sent.bear_pct ?? 50}%`;
  }

  const topicsEl = document.getElementById('crowdTopics');
  const topics = s.hot_topics || [];
  topicsEl.innerHTML = topics.length
    ? '<span class="hint" style="margin:0;">热议焦点：</span>' + topics.map(t =>
        `<span class="chip" data-topic="${esc(t.topic)}">${esc(t.topic)} (${t.count})</span>`
      ).join('')
    : '';

  const watchBar = document.getElementById('crowdWatchBar');
  const wList = crowdData.watch_authors || [];
  const wNames = crowdData.watch_author_names || {};
  watchBar.innerHTML = wList.length
    ? '<span class="hint" style="margin:0;">副观察名单：</span>' + wList.map(uid => {
        const nm = wNames[String(uid)] || ('UID ' + uid);
        return `<span class="chip watch-chip" data-watch-uid="${Number(uid)}" data-watch-name="${esc(nm)}" title="点击取消关注">👀 ${esc(nm)} ×</span>`;
      }).join('')
    : '<span class="hint" style="margin:0;">副观察名单为空：在下方任意楼友卡片点“＋关注此人”即可盯住高手发言。</span>';

  const aiCard = document.getElementById('aiSummaryCard');
  const aiSum = crowdData.ai_summary || {};
  if (aiSum && aiSum.content) {
    aiCard.style.display = 'block';
    document.getElementById('aiSummaryMeta').textContent =
      `${aiSum.slot || '解读'} | ${aiSum.model || ''} | ${aiSum.generated_at || ''}`;
    document.getElementById('aiSummaryBody').textContent = aiSum.content;
  } else {
    aiCard.style.display = 'none';
  }

  const kw = (document.getElementById('crowdSearch').value || '').trim().toLowerCase();
  const watchSet = new Set(wList.map(Number));
  let list = (crowdData.posts || []).slice();
  if (crowdFilter === 'hot') {
    list = list.filter(p => Number(p.score || 0) >= Math.min(3, hotTh)).sort((a, b) => Number(b.score || 0) - Number(a.score || 0));
  } else if (crowdFilter === 'watch') {
    list = list.filter(p => watchSet.has(Number(p.author_id)));
  } else if (crowdFilter === 'long') {
    list = list.filter(p => String(p.body_text || '').length >= 45 || (Array.isArray(p.image_urls) && p.image_urls.length > 0));
  }
  if (kw) {
    list = list.filter(p =>
      (`${p.author_name || ''} ${p.quote_text || ''} ${p.body_text || ''}`).toLowerCase().includes(kw)
    );
  }

  const box = document.getElementById('crowdList');
  if (!list.length) {
    box.innerHTML = '<p class="hint">当前筛选条件下暂无全楼发言，可切换筛选或点击“立即刷新全楼”。</p>';
    return;
  }

  box.innerHTML = list.map(p => {
    const aid = Number(p.author_id || 0);
    const isPrimary = aid === Number(crowdData.primary_author_id || 150058);
    const isWatched = watchSet.has(aid);
    const sc = Number(p.score || 0);
    const roleBadge = isPrimary
      ? '<span class="badge market">主关注</span>'
      : (isWatched ? '<span class="badge watch">副观察</span>' : '<span class="badge chat">楼友</span>');
    const scoreBadge = sc > 0 ? `<span class="badge hot">👍 ${sc}</span>` : '';
    const watchBtn = isPrimary
      ? ''
      : `<button class="btn-xs ${isWatched ? 'blue' : ''}" data-watch-uid="${aid}" data-watch-name="${esc(p.author_name || '')}">${isWatched ? '✓ 已关注' : '＋关注此人'}</button>`;
    const quoteHtml = p.quote_text
      ? `<div class="quote">回复 [${esc(p.quote_author || '楼友')}]：${esc(p.quote_text)}</div>`
      : '';
    const imgs = (Array.isArray(p.image_urls) ? p.image_urls : []).map(safeHttpUrl).filter(Boolean);
    const imgHtml = imgs.length
      ? `<div class="img-grid">${imgs.map(u => `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer"><img src="${esc(u)}" loading="lazy" referrerpolicy="no-referrer" alt="附件图" /></a>`).join('')}</div>`
      : '';
    return `
      <div class="post">
        <div class="post-head">
          ${roleBadge}
          ${scoreBadge}
          <strong>${esc(p.author_name)} #${esc(p.lou)}</strong>
          <span style="color:#94a3b8;">${esc(p.post_date)}</span>
          ${watchBtn}
        </div>
        ${quoteHtml}
        <div class="body">${esc(p.body_text)}</div>
        ${imgHtml}
        <div class="post-foot">
          <span>UID ${esc(aid)} | pid=${esc(p.pid)}</span>
          <a href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">直达 NGA 原楼 &gt;&gt;</a>
        </div>
      </div>`;
  }).join('');
}

function renderPosts(posts) {
  const box = document.getElementById('feedList');
  const filtered = currentFilter === 'market' ? posts.filter(p => p.category === '盘面') : posts;
  if (!filtered.length) {
    box.innerHTML = '<p class="hint">当前筛选下暂无发言，可点击“查看最新 5 条”预览或等待新楼层。</p>';
    return;
  }
  box.innerHTML = filtered.map(p => {
    const badgeCls = p.category === '盘面' ? 'market' : 'chat';
    const tagText = p.is_preview ? `预览·${p.category}` : p.category;
    const extraBadges =
      (p.is_edited ? '<span class="badge edited">补充编辑</span>' : '') +
      (p.is_urgent ? '<span class="badge urgent">重点</span>' : '');
    const quoteHtml = p.quote_text
      ? `<div class="quote">回复 [${esc(p.quote_author || '楼友')}]：${esc(p.quote_text)}</div>`
      : '';
    const imgs = Array.isArray(p.image_urls) ? p.image_urls : [];
    const imgHtml = imgs.length
      ? `<div class="img-grid">${imgs.map(u => `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer"><img src="${esc(u)}" loading="lazy" referrerpolicy="no-referrer" alt="附件图" /></a>`).join('')}</div>`
      : '';
    const mktHtml = p.market_snapshot
      ? `<div class="quote-pill">当时行情：${esc(p.market_snapshot)}</div>`
      : '';
    return `
      <div class="post">
        <div class="post-head">
          <span class="badge ${badgeCls}">${esc(tagText)}</span>
          ${extraBadges}
          <strong>${esc(p.author_name)} #${esc(p.lou)}</strong>
          <span style="color:#94a3b8;">${esc(p.post_date)}</span>
        </div>
        ${quoteHtml}
        <div class="body">${esc(p.body_text)}</div>
        ${imgHtml}
        ${mktHtml}
        <div class="post-foot">
          <span>pid=${esc(p.pid)}</span>
          <a href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">直达 NGA 原楼 &gt;&gt;</a>
        </div>
      </div>`;
  }).join('');
}

async function refreshAll() {
  try {
    const res = await api('/api/dashboard');
    if (!res.ok) return;
    const st = res.status;
    isRunning = !!st.is_running;
    const pill = document.getElementById('statusPill');
    pill.textContent = '● ' + st.status_text;
    pill.className = 'pill ' + st.status_mode;

    const btn = document.getElementById('btnToggle');
    if (isRunning) {
      btn.textContent = '■ 停止监控';
      btn.className = 'danger';
    } else {
      btn.textContent = '▶ 启动高频监控';
      btn.className = 'primary';
    }

    document.getElementById('metaCountdown').textContent =
      '下次检查：' + (st.next_check_sec !== null ? `${st.next_check_sec} 秒后` : '--');
    document.getElementById('metaBaseline').textContent =
      '当前基线 pid：' + (st.last_pid > 0 ? st.last_pid : '首次运行自动建立');
    document.getElementById('metaLastCheck').textContent =
      '上次检查：' + (st.last_checked ? st.last_checked.slice(11, 19) : '--');
    document.getElementById('metaServerTime').textContent = '北京时间：' + st.server_time;

    const errEl = document.getElementById('errBanner');
    if (st.last_error) {
      errEl.textContent = '最近异常：' + st.last_error;
      errEl.style.display = 'block';
    } else {
      errEl.style.display = 'none';
    }

    renderPosts(res.posts || []);
    if (currentTab === 'crowd') loadCrowd();
    if (currentTab === 'sentinel') loadSentinel(false);

    const logBox = document.getElementById('logBox');
    logBox.innerHTML = (res.logs || []).map(l =>
      `<div class="log-${esc(l.level)}">${esc(l.text)}</div>`
    ).join('');
    logBox.scrollTop = logBox.scrollHeight;
  } catch (e) {}
}

document.addEventListener('click', (ev) => {
  const topicEl = ev.target.closest('[data-topic]');
  if (topicEl) {
    applyTopicSearch(topicEl.dataset.topic || '');
    return;
  }
  const watchEl = ev.target.closest('[data-watch-uid]');
  if (watchEl) {
    toggleWatchAuthor(Number(watchEl.dataset.watchUid || 0), watchEl.dataset.watchName || '');
  }
});

(async function init() {
  try {
    const res = await api('/api/session');
    if (res.authenticated) showApp();
    else showLogin();
  } catch (e) {
    showLogin();
  }
})();
</script>
</body>
</html>
"""


_SYNC_TOKEN_GET_PATHS = frozenset({"/api/sync/poll", "/api/sync/state", "/api/sync/hub"})
_SYNC_TOKEN_POST_PATHS = frozenset({
    "/api/sync/state",
    "/api/sentinel/ask",
    "/api/sentinel/screener",
    "/api/sentinel/nightly-review",
})


class _HardenedThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32


def make_handler(manager: MonitorManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, format: str, *args: Any) -> None:
            # 静默常规 HTTP 访问日志，保持监控日志干净
            return

        def _is_trusted_proxy(self) -> bool:
            peer = self.client_address[0] if self.client_address else ""
            return peer in manager.get_trusted_proxies()

        def _client_ip(self) -> str:
            peer = self.client_address[0] if self.client_address else "unknown"
            if self._is_trusted_proxy():
                real_ip = (self.headers.get("X-Real-IP") or "").strip()
                if real_ip:
                    return real_ip
                xff = self.headers.get("X-Forwarded-For", "")
                if xff:
                    trusted = manager.get_trusted_proxies()
                    hops = [h.strip() for h in xff.split(",") if h.strip()]
                    for hop in reversed(hops):
                        if hop not in trusted:
                            return hop
                    if hops:
                        return hops[-1]
            return peer

        def _session_token(self) -> str:
            raw_cookie = self.headers.get("Cookie", "")
            if not raw_cookie:
                return ""
            jar = http_cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return ""
            morsel = jar.get("nga_watcher_session")
            return morsel.value if morsel else ""

        def _api_token(self) -> str:
            tok = str(self.headers.get("X-API-Token") or "").strip()
            if tok:
                return tok
            auth = str(self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return ""

        def _is_admin_authed(self) -> bool:
            return manager.is_session_valid(self._session_token())

        def _is_token_authed(self) -> bool:
            return manager.is_api_token_valid(self._api_token())

        def _is_authed(self) -> bool:
            return self._is_admin_authed() or self._is_token_authed()

        def _check_csrf(self) -> bool:
            # 仅对使用浏览器 Cookie 会话的写请求做同源校验（API Token 鉴权不受 Cookie CSRF 影响）
            if not self._is_admin_authed():
                return True
            sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch == "cross-site":
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                host = (self.headers.get("Host") or "").strip().lower()
                orig_netloc = (urllib_parse.urlparse(origin).netloc or "").strip().lower()
                if host and orig_netloc and orig_netloc != host:
                    return False
            return True

        def _send_security_headers(self, *, is_html: bool = False) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if is_html:
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' https: http: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
                )

        def _send_json(self, status_code: int, payload: dict[str, Any], set_cookie: str | None = None) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            if set_cookie is not None:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> tuple[bool, dict[str, Any]]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError:
                return False, {}
            if length < 0 or length > 262144:
                return False, {}
            if length == 0:
                return True, {}
            raw = self.rfile.read(length)
            try:
                val = json.loads(raw.decode("utf-8"))
                return True, (val if isinstance(val, dict) else {})
            except Exception:
                return False, {}

        def do_GET(self) -> None:
            parsed = urllib_parse.urlparse(self.path)
            path = parsed.path

            if path == "/":
                data = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self._send_security_headers(is_html=True)
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/health":
                self._send_json(200, {"ok": True})
                return

            if path == "/api/session":
                self._send_json(200, {"ok": True, "authenticated": self._is_admin_authed()})
                return

            is_admin = self._is_admin_authed()
            is_tok = (not is_admin) and self._is_token_authed()
            if not is_admin and not is_tok:
                self._send_json(401, {"ok": False, "message": "请先登录后台"})
                return
            if is_tok and path not in _SYNC_TOKEN_GET_PATHS:
                self._send_json(403, {"ok": False, "message": "协同 API Token 仅限访问同步接口"})
                return

            if path == "/api/dashboard":
                with manager._lock:
                    posts_snap = list(manager.recent_posts)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": manager.get_public_status(),
                        "posts": posts_snap,
                        "logs": manager.log_buffer.snapshot()[-120:],
                    },
                )
                return

            if path == "/api/config":
                self._send_json(200, {"ok": True, "config": manager.get_editable_config()})
                return

            if path == "/api/crowd":
                self._send_json(200, {"ok": True, "crowd": manager.get_crowd_payload()})
                return

            if path == "/api/sentinel":
                self._send_json(200, {"ok": True, "sentinel": manager.get_sentinel_payload()})
                return

            if path == "/api/sync/poll":
                qs = urllib_parse.parse_qs(parsed.query)
                try:
                    since_id = int((qs.get("since_id") or ["0"])[0])
                except ValueError:
                    since_id = 0
                try:
                    state_rev = int((qs.get("state_rev") or ["0"])[0])
                except ValueError:
                    state_rev = 0
                try:
                    limit = int((qs.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
                self._send_json(200, manager.get_sync_poll(since_id=since_id, state_rev=state_rev, limit=limit))
                return

            if path == "/api/sync/state":
                self._send_json(200, {"ok": True, "state": manager.get_sync_state()})
                return

            if path == "/api/sync/hub":
                self._send_json(200, manager.get_sync_hub())
                return

            if path == "/api/archive/download":
                archive = manager.archive_path
                content = (
                    archive.read_bytes()
                    if archive.exists()
                    else "# 尚无本地发言存档，监控捕获新发言后将自动写入。\n".encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{archive.name}"')
                self.send_header("Content-Length", str(len(content)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(content)
                return

            self._send_json(404, {"ok": False, "message": "接口不存在"})

        def _is_https(self) -> bool:
            if not self._is_trusted_proxy():
                return False
            return self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"

        def do_POST(self) -> None:
            parsed = urllib_parse.urlparse(self.path)
            path = parsed.path
            sec_attr = "; Secure" if self._is_https() else ""

            ok_body, body = self._read_json_body()
            if not ok_body:
                self._send_json(400, {"ok": False, "message": "无效的请求体或 Content-Length"})
                return

            if path == "/api/login":
                ok, token, msg = manager.verify_login(str(body.get("password", "")), self._client_ip())
                if ok:
                    cookie = f"nga_watcher_session={token}; Path=/; HttpOnly; SameSite=Strict{sec_attr}; Max-Age=604800"
                    res_payload: dict[str, Any] = {"ok": True, "message": msg}
                    if body.get("issue_token"):
                        res_payload["api_token"] = manager.get_api_token()
                    self._send_json(200, res_payload, set_cookie=cookie)
                else:
                    self._send_json(403, {"ok": False, "message": msg})
                return

            if path == "/api/logout":
                if not self._check_csrf():
                    self._send_json(403, {"ok": False, "message": "跨站请求被拒绝"})
                    return
                manager.revoke_session(self._session_token())
                cookie = f"nga_watcher_session=; Path=/; HttpOnly; SameSite=Strict{sec_attr}; Max-Age=0"
                self._send_json(200, {"ok": True, "message": "已退出"}, set_cookie=cookie)
                return

            is_admin = self._is_admin_authed()
            is_tok = (not is_admin) and self._is_token_authed()
            if not is_admin and not is_tok:
                self._send_json(401, {"ok": False, "message": "请先登录后台"})
                return
            if is_tok and path not in _SYNC_TOKEN_POST_PATHS:
                self._send_json(403, {"ok": False, "message": "协同 API Token 无权调用该管理接口"})
                return
            if is_admin and not self._check_csrf():
                self._send_json(403, {"ok": False, "message": "跨站请求被拒绝"})
                return

            if path == "/api/config":
                ok, msg = manager.update_config(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/token/rotate":
                new_tok = manager.rotate_api_token()
                self._send_json(200, {"ok": True, "message": "API Token 已轮换", "api_token": new_tok})
                return

            if path == "/api/start":
                ok, msg = manager.start()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/stop":
                ok, msg = manager.stop()
                self._send_json(200, {"ok": ok, "message": msg})
                return

            if path == "/api/check-now":
                ok, msg, posts = manager.trigger_check_now()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "posts": posts})
                return

            if path == "/api/preview":
                ok, msg, posts = manager.fetch_latest_preview()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "posts": posts})
                return

            if path == "/api/test-notify":
                ok, msg = manager.test_notify()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/crowd/refresh":
                ok, msg, crowd = manager.refresh_crowd_now()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd})
                return

            if path == "/api/crowd/watch-author":
                ok, msg, crowd = manager.toggle_watch_author(body.get("author_id"), str(body.get("author_name", "")))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd})
                return

            if path == "/api/crowd/ai-summary":
                ok, msg, crowd = manager.run_ai_crowd_summary(push=bool(body.get("push", False)))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd})
                return

            if path == "/api/sentinel/refresh":
                ok, msg, sent_payload = manager.refresh_sentinel_now()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload})
                return

            if path == "/api/sentinel/config":
                ok, msg, sent_payload = manager.update_sentinel_config(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload})
                return

            if path == "/api/sentinel/nightly-review":
                ok, msg, sent_payload = manager.run_nightly_review_now(push=bool(body.get("push", False)))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload})
                return

            if path == "/api/sentinel/ask":
                ok, msg, reply = manager.ask_sentinel_ai_now(str(body.get("question", "")))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "reply": reply})
                return

            if path == "/api/sentinel/screener":
                ok, msg, sent_payload = manager.run_screener_now(
                    push=bool(body.get("push", False)),
                    date_str=str(body.get("date", "")),
                )
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload})
                return

            if path == "/api/sync/state":
                code, msg, sync_payload = manager.apply_sync_state(body)
                sync_payload["message"] = msg
                self._send_json(code, sync_payload)
                return

            self._send_json(404, {"ok": False, "message": "接口不存在"})

    return Handler


def create_server(manager: MonitorManager, host: str, port: int) -> ThreadingHTTPServer:
    return _HardenedThreadingHTTPServer((host, port), make_handler(manager))


def main() -> int:
    parser = argparse.ArgumentParser(description="NGA -阿狼- 高频监控 VPS 网页后台")
    parser.add_argument("--config", default="config.json", help="配置文件路径（默认 config.json）")
    parser.add_argument("--host", default="", help="监听地址（默认读取 config.json，通常 0.0.0.0）")
    parser.add_argument("--port", type=int, default=0, help="监听端口（默认读取 config.json，通常 8765）")
    parser.add_argument("--no-autostart", action="store_true", help="启动后台时不自动开始轮询")
    args = parser.parse_args()

    base_dir = watcher.get_app_dir()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = base_dir / config_path

    manager = MonitorManager(base_dir=base_dir, config_path=config_path)
    web_cfg = manager.cfg.get("web", {})
    host = args.host or str(web_cfg.get("host", "0.0.0.0"))
    port = args.port or int(web_cfg.get("port", 8765))

    if (
        not args.no_autostart
        and bool(web_cfg.get("auto_start", True))
        and watcher.is_cookie_configured(str(manager.cfg.get("nga_cookie", "")))
    ):
        ok, msg = manager.start()
        manager.logger.info("自动启动监控结果：%s (%s)", ok, msg)

    server = create_server(manager, host, port)

    def _on_term(signum: int, _frame: Any) -> None:
        manager.logger.info("收到系统退出信号 %s，正在优雅关闭后台服务...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _on_term)
            except Exception:
                pass

    manager.logger.info("Web 管理后台已启动：http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        manager.logger.info("收到退出信号，正在安全关闭后台服务...")
    finally:
        manager.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
