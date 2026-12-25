#!/usr/bin/env python3
"""
NGA -阿狼- 发言高频监控 VPS 轻量网页管理后台（纯 Python 3 标准库，零第三方依赖）。

特性：
1. 适配 Linux VPS（Ubuntu / Debian / CentOS）与 Windows，支持手机/电脑浏览器随时访问；
2. 内置密码登录保护 + HttpOnly Session Cookie + 登录防爆破限速；
3. 支持在网页随时修改 NGA UID / CID、帖子 TID、作者 UID、轮询频率与 6 大手机推送渠道；
4. 支持服务启动后自动开启高频监控（VPS 重启不掉线）、手动立即抓一次、预览最新 5 条、测试推送；
5. 发言流、盘面哨兵、全楼观察、运行日志与完整 Markdown 存档下载。

网页本体在 ``server/static``（由 ``server/web_static.py`` 载入），本模块只提供接口与监控调度。
"""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
import gzip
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
from typing import Any, Callable
from urllib import parse as urllib_parse
import zlib

from core import ai_text, event_bus, market_data, market_view, sync_schema
from server import alang_watch, etf_burst, index_compare, security as server_security, web_static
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


def _with_blocks(doc: dict[str, Any], text_key: str = "content") -> dict[str, Any]:
    """给 AI 文档附上排版用的分块；原文保持不变，便于复制与兼容旧客户端。"""
    out = dict(doc)
    if out.get(text_key):
        out["blocks"] = ai_text.parse_ai_blocks(out[text_key])
    return out


def _fingerprint(*parts: Any) -> str:
    """内容指纹：前端据此判断某块数据是否需要重新拉取。"""
    return f"{zlib.crc32(repr(parts).encode('utf-8')):08x}"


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
        self.index_board = index_compare.IndexBoard(self.logger)
        self.burst_watch = etf_burst.BurstWatch(self.logger)
        self.alang = alang_watch.AlangWatch(self.logger, self.logs_dir / "alang_ai.json")
        self._alang_thread: threading.Thread | None = None
        self._alang_turn = threading.Lock()  # 停了马上又启动时，上一个线程可能还没走完这一步，不能一起看盘
        self._alang_push: threading.Thread | None = None  # 正在往手机上推的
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
        self._burst_stop = threading.Event()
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

    def get_recent_posts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(p) for p in self.recent_posts]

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
                    **{k: str(ai_cfg.get(k, "")) for k in ("live_base_url", "live_api_key", "live_model")},
                },
                "sentinel": self.get_sentinel_config(),
                "web": {
                    "auto_start": bool(web_cfg.get("auto_start", True)),
                },
            }

    def update_config(self, payload: dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            backup = json.loads(json.dumps(self.cfg))
            ok, msg = self._update_config_locked(payload)
            if not ok:
                # 任何一项校验失败都整体回滚，避免「提示保存失败、实际已改了一半」
                self.cfg = backup
            return ok, msg

    def _update_config_locked(self, payload: dict[str, Any]) -> tuple[bool, str]:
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
                ends = ("", "live_")  # 平时用的接口、盯盘专用的接口
                old = {e: (str(cur_ai.get(f"{e}base_url", "")).strip().rstrip("/"), str(cur_ai.get(f"{e}api_key", "")).strip()) for e in ends}
                for new_base_url in (str(ai_in.get(f"{e}base_url", "")).strip() for e in ends):
                    if new_base_url:
                        try:
                            server_security.validate_outbound_url(new_base_url, allow_http=True, allow_private=True)
                        except ValueError as exc:
                            return False, f"AI Base URL 不合法：{exc}"
                for bkey in ("enabled", "use_in_digest"):
                    if bkey in ai_in:
                        cur_ai[bkey] = bool(ai_in[bkey])
                for skey in ("base_url", "api_key", "model", "custom_prompt", "live_base_url", "live_api_key", "live_model"):
                    if skey in ai_in:
                        cur_ai[skey] = str(ai_in[skey]).strip()
                # 防 API Key 劫持外泄：修改 base_url 且未同时传入新 api_key 时清空原 api_key
                for e, (old_base_url, old_api_key) in old.items():
                    new_base_norm = str(cur_ai.get(f"{e}base_url", "")).strip().rstrip("/")
                    incoming_key = str(ai_in.get(f"{e}api_key", "")).strip()
                    if old_base_url and new_base_norm and new_base_norm != old_base_url:
                        if not incoming_key or incoming_key == old_api_key:
                            cur_ai[f"{e}api_key"] = ""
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
                return False, "尚未填写有效的 NGA UID 和 CID，请先在「设置 → 监控账号」保存。"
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
            # 每次启动换一个停止信号：上一个线程就算还没退干净，也不会和新的一起跑下去
            self._burst_stop.set()
            self._burst_stop = threading.Event()
            threading.Thread(target=self._burst_loop, args=(self._burst_stop,), daemon=True, name="etf-burst-alert").start()
            self._alang_thread = threading.Thread(target=self._alang_loop, args=(self._burst_stop,), daemon=True, name="alang-watch")
            self._alang_thread.start()
            return True, "高频监控已启动"

    def stop(self) -> tuple[bool, str]:
        thread_to_join: threading.Thread | None = None
        with self._lock:
            self.is_running = False
            self._stop_event.set()
            self._burst_stop.set()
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
            return False, "未启用任何手机推送渠道，请先在「设置 → 推送渠道」填写 Bark/飞书/钉钉/企微/PushPlus/Server酱 并保存。"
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
                "ai_summary": _with_blocks(self.latest_ai_summary),
            }

    def run_ai_crowd_summary(self, push: bool = False) -> tuple[bool, str, dict[str, Any]]:
        if not self._ai_summary_lock.acquire(blocking=False):
            return False, "已有 AI 全楼解读正在生成中，请稍候片刻。", {}
        try:
            with self._lock:
                cfg_snap = json.loads(json.dumps(self.cfg))
                ai_cfg = cfg_snap.get("ai") or {}
                if not str(ai_cfg.get("api_key", "")).strip():
                    return False, "请先在「设置 → AI 接口」填入 API Key 并保存。", {}
                crowd_snap = list(self.crowd_posts)
                primary_snap = list(self.recent_posts)
                sentinel_snap = dict(self.sentinel_snapshot)

            if not crowd_snap and watcher.is_cookie_configured(str(cfg_snap.get("nga_cookie", ""))):
                ok_rf, _, _ = self.refresh_crowd_now()
                if ok_rf:
                    with self._lock:
                        crowd_snap = list(self.crowd_posts)

            if not crowd_snap:
                return False, "暂无全楼发言缓存，请先在「全楼」页点「刷新」。", {}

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
                "key_levels": market_view.build_key_levels(self.sentinel_snapshot),
                "position_gauge": market_view.build_position_gauge(self.sentinel_snapshot),
                "ai_summary": _with_blocks(self.latest_ai_summary),
                "nightly_review": _with_blocks(self.latest_nightly_review),
                "screener": dict(self.latest_screen),
                "screener_config": self.get_screener_config(),
            }

    def get_index_board(self) -> dict[str, Any]:
        """指数实时对比；取行情时不占全局锁，慢了也不拖累监控。"""
        with self._lock:
            conf = index_compare.clean_config(self.cfg.get("index_compare"))
        return self._index_payload(conf)

    def _index_payload(self, conf: dict[str, Any]) -> dict[str, Any]:
        self.burst_watch.kick()
        with self._lock:
            push = etf_burst.push_on(self.cfg)
        return {**self.index_board.payload(conf), "bursts": {**self.burst_watch.payload(), "push": push}}

    def update_index_board(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        codes = payload.get("codes")
        if codes is not None and not (isinstance(codes, list) and any(c in codes for c in index_compare.NAMES)):
            return False, "至少留一个指数。", {}
        change = {k: payload[k] for k in ("codes", "base") if payload.get(k)}
        with self._lock:
            conf = index_compare.clean_config({**index_compare.clean_config(self.cfg.get("index_compare")), **change})
            self.cfg["index_compare"] = conf
            if isinstance(payload.get("burst_push"), bool):
                self.cfg["etf_burst"] = {"push": payload["burst_push"]}
            watcher.save_config(self.config_path, self.cfg)
        return True, "", self._index_payload(conf)

    def _burst_loop(self, stop: threading.Event) -> None:
        """盘中盯着指数基金；和发言监控分开跑，互不拖累。"""
        wait = etf_burst.POLL_SEC
        while not stop.wait(wait):
            try:
                self._check_bursts()
                wait = etf_burst.POLL_SEC
            except Exception as exc:
                self.logger.warning("基金异动提醒异常（不影响其他监控）：%s", exc)
                wait = 60.0

    def _check_bursts(self, now: datetime | None = None) -> None:
        """有基金放量满 10 亿就推送；先记下再推，宁可漏一条也不重复响。"""
        now = now or datetime.now(watcher.BEIJING_TZ)
        with self._lock:
            push = etf_burst.push_on(self.cfg)
        if not push or not market_data.is_continuous_trading(now):
            return
        self.burst_watch.update(now)
        board = self.burst_watch.payload(now)
        with self._lock:
            due, sent = etf_burst.alerts_due(board, self.state.get("etf_burst"))
            if not due:
                return
            self.state["etf_burst"] = sent
            watcher.save_state(self.state_path, self.state)
            notify_cfg = dict(self.cfg.get("notify") or {})
        for row in due:
            title, body, url = etf_burst.alert_text(row)
            # 桌面端按「量能」弹窗，标题里的方括号会显示成类型
            channels = watcher.send_notifications(title, body, url, notify_cfg, self.logger, group="NGA-ETF", category="volume", symbol=row["code"])
            self.logger.info("基金异动已推送至：%s | %s", ", ".join(channels) or "无渠道", title)

    # ------------------------------------------------------------ AI 阿狼

    def get_alang(self) -> dict[str, Any]:
        with self._lock:
            conf = alang_watch.clean_config(self.cfg.get("alang_ai"))
            ai_cfg = dict(self.cfg.get("ai") or {})
            # NGA 要重新登录时主循环会停，盘面照看，只是他的新发言进不来，两件事分开说
            running = bool(self._alang_thread and self._alang_thread.is_alive()) and not self._burst_stop.is_set()
            posting = self.is_running
        return {**self.alang.payload(datetime.now(watcher.BEIJING_TZ), ai_cfg), **conf, "running": running, "posting": posting}

    def get_alang_day(self, date: str) -> dict[str, Any]:
        return self.alang.day(datetime.now(watcher.BEIJING_TZ), date)

    def update_alang(self, payload: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        change = {k: payload[k] for k in ("enabled", "push") if isinstance(payload.get(k), bool)}
        if not change:
            return False, "没有要改的内容。", {}
        with self._lock:
            self.cfg["alang_ai"] = {**alang_watch.clean_config(self.cfg.get("alang_ai")), **change}
            watcher.save_config(self.config_path, self.cfg)
        return True, "", self.get_alang()

    def _alang_loop(self, stop: threading.Event) -> None:
        """盘中让 AI 阿狼一直看着；自己一个线程，出错歇一分钟，不影响别的监控。"""
        while not self.alang.rest(stop, alang_watch.POLL_SEC):
            try:
                self._check_alang()
            except Exception as exc:
                self.logger.warning("AI 阿狼异常（不影响其他监控）：%s", exc)
                stop.wait(60.0)

    def _check_alang(self, now: datetime | None = None) -> None:
        with self._alang_turn:
            self._watch_alang(now or datetime.now(watcher.BEIJING_TZ))

    def _watch_alang(self, now: datetime) -> None:
        with self._lock:
            conf = alang_watch.clean_config(self.cfg.get("alang_ai"))
            ai_cfg = dict(self.cfg.get("ai") or {})
            posts = list(self.recent_posts)
        if not conf["enabled"]:
            self.alang.drop_unsent()
            return
        self.burst_watch.kick()  # 没开放量推送时那边不会自己取
        funds = self.burst_watch.payload(now)
        bursts = sorted(funds["rows"], key=lambda r: r["from"]) if funds["today"] else []
        try:
            self.alang.step(now, ai_cfg, posts, bursts)
        finally:  # 这一步就算后面出了错，已经定下来的提醒也要推出去
            if conf["push"]:
                self._push_alang(now)
            else:
                for title in self.alang.drop_unsent():
                    self.logger.info("AI 阿狼提醒，推送关着：%s", title)

    def _push_alang(self, now: datetime) -> None:
        """推送在旁边的线程里跑，渠道卡住的时候盯盘不能跟着停。上一批还没推完的，新来的排在后面，它会接着推。"""
        if (self._alang_push and self._alang_push.is_alive()) or not self.alang.to_send(now):
            return
        start = time.monotonic()
        self._alang_push = threading.Thread(target=self._flush_alang, args=(lambda: now + timedelta(seconds=time.monotonic() - start),), daemon=True, name="alang-push")
        self._alang_push.start()
        self._alang_push.join(alang_watch.PUSH_SEC)

    def _flush_alang(self, clock: Callable[[], datetime]) -> None:
        while batch := self.alang.to_send(clock()):
            for alert in batch:
                with self._lock:
                    conf = alang_watch.clean_config(self.cfg.get("alang_ai"))
                    notify_cfg = dict(self.cfg.get("notify") or {})
                if not (conf["enabled"] and conf["push"]):
                    return
                if not self.alang.wanted(alert):
                    continue
                if alert.again:
                    notify_cfg["windows_toast"] = False  # 电脑上弹过了，补推只为手机
                try:
                    channels = watcher.send_notifications(
                        alert.title, alert.body, "https://quote.eastmoney.com/sh588170.html", notify_cfg, self.logger,
                        level="timeSensitive" if alert.urgent else "", group="NGA-AlangAI", category="sentinel", symbol="588170", event=not alert.again,
                    )
                except Exception as exc:
                    self.logger.warning("AI 阿狼提醒推送出错：%s", exc)
                    channels = []
                phone = any(str(notify_cfg.get(k) or "").strip() for k in watcher.PUSH_KEYS)
                out = any(c != "windows_toast" for c in channels)  # 电脑上弹窗弹没弹出来看不出，不算推到了
                self.alang.delivered(alert, out if phone else None, clock())
                self.logger.info("AI 阿狼提醒，推送至：%s | %s", "没推出去" if phone and not out else ", ".join(channels) or "没填推送渠道", alert.title)

    def get_revs(self) -> dict[str, str]:
        """各数据块的内容指纹：前端只在指纹变化时才拉取对应的大包。"""
        with self._lock:
            snap = self.sentinel_snapshot or {}
            ai_at = self.latest_ai_summary.get("generated_at")
            return {
                "posts": _fingerprint(
                    [
                        (p.get("pid"), p.get("timestamp"), p.get("is_edited"), p.get("is_preview"), len(str(p.get("body_text") or "")))
                        for p in self.recent_posts
                    ]
                ),
                "crowd": _fingerprint(
                    [(p.get("pid"), p.get("score")) for p in self.crowd_posts],
                    self.crowd_summary.get("updated_at"),
                    ai_at,
                    self.cfg.get("crowd") or {},
                ),
                "sentinel": _fingerprint(
                    snap.get("updated_at"),
                    len(snap.get("alerts_today") or []),
                    snap.get("position"),
                    snap.get("targets"),
                    ai_at,
                    self.latest_nightly_review.get("generated_at"),
                    self.latest_screen.get("generated_at"),
                    self.get_sentinel_config(),
                    self.get_screener_config(),
                ),
                "config": _fingerprint(self.get_editable_config()),
            }

    def get_pulse(self) -> dict[str, Any]:
        """网页轮询用的轻量心跳：运行状态、顶部行情条与各数据块指纹。

        避免每隔几秒重复下载并重绘整页。
        """
        with self._lock:
            newest = next((p for p in self.recent_posts if not p.get("is_preview")), {})
            return {
                "ok": True,
                "status": self.get_public_status(),
                "revs": self.get_revs(),
                "latest_post": {"pid": int(newest.get("pid") or 0), "timestamp": int(newest.get("timestamp") or 0)},
                "ticker": self._build_ticker_locked(),
            }

    def _build_ticker_locked(self) -> dict[str, Any]:
        snap = self.sentinel_snapshot or {}
        sym = snap.get("symbol") or {}
        idx = snap.get("index") or {}
        gauge = snap.get("gauge") or {}
        mv = snap.get("market_volume") or {}
        reg = snap.get("regime") or {}

        def _quote(q: dict[str, Any], short: bool = False) -> dict[str, Any] | None:
            if not q.get("price"):
                return None
            code = str(q.get("code") or "")
            row = {
                "name": str(q.get("name") or q.get("short_code") or code),
                "price": q.get("price"),
                "digits": market_view.price_digits(code),
                "chg_pct": q.get("chg_pct"),
            }
            if short and q.get("short_code"):
                row["short"] = str(q["short_code"])  # 窄屏用代码代替长名字
            return row

        return {
            "updated_at": str(snap.get("updated_at") or ""),
            "symbol": _quote(sym, short=True),
            "index": _quote(idx),
            "gauge": _quote(gauge),
            "volume": {"total_yi": mv.get("total_amount_yi"), "delta_pct": mv.get("delta_pct")} if mv.get("total_amount_yi") else None,
            "regime": {"state": reg.get("effective_state"), "label": reg.get("state_label")} if reg.get("effective_state") else None,
            "alert": market_view.build_level_alert(snap),
            "wolf": self.alang.brief(datetime.now(watcher.BEIJING_TZ)) if alang_watch.clean_config(self.cfg.get("alang_ai"))["enabled"] else None,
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
            snap = dict(self.sentinel_snapshot)
        return {
            "ok": True,
            "state_revision": cur_rev,
            "brief": brief,
            "market": {
                "key_levels": market_view.build_key_levels(snap),
                "position_gauge": market_view.build_position_gauge(snap),
                "alert": market_view.build_level_alert(snap),
                "position": dict(snap.get("position") or {}),
                "quotes": [q for q in (snap.get("index"), snap.get("kc50"), snap.get("gauge"), *(snap.get("weights") or [])) if q],
            },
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
            backup = json.loads(json.dumps(self.cfg))
            ok, err = self._apply_sentinel_fields(payload)
            if not ok:
                self.cfg = backup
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
                    return False, "请先在「设置 → AI 接口」填入 API Key 并保存。", {}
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
                return False, "请先在「设置 → AI 接口」填入 API Key 并保存。", {}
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
        if re.search(r"跌停|焚[诀决]", q_clean):
            alang_posts += screener.method_notes()  # 只取最后 25 条，放末尾才不会被挤掉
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
        return True, f"AI 参谋已回复（{reply['model']}）", _with_blocks(reply, "answer")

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
                ask = res.get("to_judge") or []
                msg = f"双跌停筛选完成（{res.get('date')}）：跌停池 {res.get('pool_total', 0)} 只，符合 {len(cands)} 只"
                if ask:
                    msg += f"，要你定 {len(ask)} 只"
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


_SYNC_TOKEN_GET_PATHS = frozenset({"/api/sync/poll", "/api/sync/state", "/api/sync/hub"})
_SYNC_TOKEN_POST_PATHS = frozenset({
    "/api/sync/state",
    "/api/crowd/refresh",
    "/api/sentinel/ask",
    "/api/sentinel/screener",
    "/api/sentinel/nightly-review",
})


class _HardenedThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32

    def handle_error(self, request: Any, client_address: Any) -> None:
        # 手机切走页面时连接会断在半路，不算错误，不往日志里写一大段
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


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
                # 页面不含任何内联脚本与内联样式，论坛内容即使混入标签也无法执行
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "img-src 'self' https: http: data:; connect-src 'self'; object-src 'none'; "
                    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
                )

        def _accepts_gzip(self) -> bool:
            return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

        def _send_json(
            self,
            status_code: int,
            payload: dict[str, Any],
            set_cookie: str | None = None,
            *,
            compress: bool = False,
        ) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            packed = compress and len(data) > 1024 and self._accepts_gzip()
            if packed:
                data = gzip.compress(data, compresslevel=5)
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if compress:
                self.send_header("Vary", "Accept-Encoding")
            if packed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            if set_cookie is not None:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(data)

        def _send_asset(self, asset: web_static.Asset, *, is_html: bool = False) -> None:
            etag = f'W/"{asset.digest}"'
            if etag in (self.headers.get("If-None-Match") or ""):
                self.send_response(304)
                body = b""
            else:
                packed = bool(asset.gzipped) and self._accepts_gzip()
                body = asset.gzipped if packed else asset.body
                self.send_response(200)
                self.send_header("Content-Type", asset.content_type)
                self.send_header("Content-Length", str(len(body)))
                if packed:
                    self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache" if is_html else "public, max-age=31536000, immutable")
            self._send_security_headers(is_html=is_html)
            self.end_headers()
            self.wfile.write(body)

        def _serve_static(self, path: str) -> None:
            try:
                bundle = web_static.get_bundle()
            except (OSError, ValueError) as exc:
                # 网页资源缺失不应影响监控本身，只提示重新部署
                manager.logger.error("网页资源载入失败：%s", exc)
                self._send_json(500, {"ok": False, "message": "网页资源缺失，请重新部署 server/static 目录。"})
                return
            if path == "/":
                self._send_asset(bundle.index, is_html=True)
                return
            asset = bundle.files.get(path)
            if asset is None:
                self._send_json(404, {"ok": False, "message": "资源不存在"})
                return
            self._send_asset(asset)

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

            if path == "/" or path.startswith(web_static.URL_PREFIX):
                self._serve_static(path)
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

            if path == "/api/pulse":
                self._send_json(200, manager.get_pulse())
                return

            if path in ("/api/posts", "/api/config", "/api/crowd", "/api/sentinel"):
                # 先取指纹再取内容：两步之间若有更新，前端最多多拉一次，不会漏
                name = path.rsplit("/", 1)[-1]
                body: dict[str, Any] = {"ok": True, "rev": manager.get_revs()[name]}
                if name == "posts":
                    body["posts"] = manager.get_recent_posts()
                elif name == "crowd":
                    body["crowd"] = manager.get_crowd_payload()
                elif name == "sentinel":
                    body["sentinel"] = manager.get_sentinel_payload()
                else:
                    body["config"] = manager.get_editable_config()
                self._send_json(200, body, compress=name != "config")
                return

            if path == "/api/index-compare":
                self._send_json(200, {"ok": True, "board": manager.get_index_board()}, compress=True)
                return

            if path == "/api/alang":
                self._send_json(200, {"ok": True, "alang": manager.get_alang()}, compress=True)
                return

            if path == "/api/alang/day":
                date = (urllib_parse.parse_qs(parsed.query).get("date") or [""])[0]
                self._send_json(200, {"ok": True, "day": manager.get_alang_day(date)}, compress=True)
                return

            if path == "/api/logs":
                self._send_json(200, {"ok": True, "logs": manager.log_buffer.snapshot()}, compress=True)
                return

            if path == "/api/dashboard":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": manager.get_public_status(),
                        "posts": manager.get_recent_posts(),
                        "logs": manager.log_buffer.snapshot()[-120:],
                    },
                    compress=True,
                )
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
                self._send_json(200, manager.get_sync_hub(), compress=True)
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
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd}, compress=True)
                return

            if path == "/api/crowd/watch-author":
                ok, msg, crowd = manager.toggle_watch_author(body.get("author_id"), str(body.get("author_name", "")))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd}, compress=True)
                return

            if path == "/api/crowd/ai-summary":
                ok, msg, crowd = manager.run_ai_crowd_summary(push=bool(body.get("push", False)))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "crowd": crowd}, compress=True)
                return

            if path == "/api/index-compare":
                ok, msg, board = manager.update_index_board(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "board": board}, compress=True)
                return

            if path == "/api/alang":
                ok, msg, alang = manager.update_alang(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "alang": alang}, compress=True)
                return

            if path == "/api/sentinel/refresh":
                ok, msg, sent_payload = manager.refresh_sentinel_now()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload}, compress=True)
                return

            if path == "/api/sentinel/config":
                ok, msg, sent_payload = manager.update_sentinel_config(body)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload}, compress=True)
                return

            if path == "/api/sentinel/nightly-review":
                ok, msg, sent_payload = manager.run_nightly_review_now(push=bool(body.get("push", False)))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload}, compress=True)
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
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "sentinel": sent_payload}, compress=True)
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
