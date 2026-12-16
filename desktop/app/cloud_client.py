"""云端大脑（bocchi VPS）HTTP/JSON 轻量客户端：纯 Python 标准库，无 QtNetwork 依赖。"""

from __future__ import annotations

import json
from typing import Any, Optional
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class CloudApiError(RuntimeError):
    """云端接口调用失败（附带 HTTP 状态码便于识别 401/409）。"""

    def __init__(self, message: str, status: int = 0, payload: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.payload = payload if isinstance(payload, dict) else {}


class CloudClient:
    """带浏览器 User-Agent（穿透反代）与 X-API-Token 鉴权的协同终端客户端。"""

    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = self._norm_url(base_url)
        self.token = str(token or "").strip()

    @staticmethod
    def _norm_url(raw: str) -> str:
        u = str(raw or "").strip().rstrip("/")
        if u and not u.startswith(("http://", "https://")):
            u = "https://" + u
        return u

    def configure(self, base_url: str, token: str = "") -> None:
        self.base_url = self._norm_url(base_url)
        self.token = str(token or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.token)

    def _request(
        self,
        path: str,
        method: str = "GET",
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 8.0,
        auth: bool = True,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise CloudApiError("未配置云端地址")
        url = self.base_url + path
        headers: dict[str, str] = {
            "User-Agent": _BROWSER_UA,
            "Accept": "application/json",
            "Connection": "close",
        }
        if auth and self.token:
            headers["X-API-Token"] = self.token
        data: Optional[bytes] = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        req = urllib_request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {"ok": True}
        except urllib_error.HTTPError as exc:
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
                err_obj = json.loads(raw_err)
            except Exception:
                err_obj = {}
            msg = str(err_obj.get("message") or f"HTTP {exc.code}") if isinstance(err_obj, dict) else f"HTTP {exc.code}"
            raise CloudApiError(msg, status=exc.code, payload=err_obj if isinstance(err_obj, dict) else {}) from exc
        except urllib_error.URLError as exc:
            raise CloudApiError(f"连接失败：{exc.reason}") from exc
        except Exception as exc:
            raise CloudApiError(str(exc)) from exc

    def health(self, timeout: float = 5.0) -> bool:
        res = self._request("/api/health", timeout=timeout, auth=False)
        return bool(res.get("ok"))

    def login_for_token(self, password: str, timeout: float = 8.0) -> str:
        """用 Web 后台密码换取长效 API Token（仅内存传输，不入日志）。"""
        res = self._request(
            "/api/login",
            method="POST",
            payload={"password": str(password or ""), "issue_token": True},
            timeout=timeout,
            auth=False,
        )
        tok = str(res.get("api_token") or "").strip()
        if not tok:
            raise CloudApiError(str(res.get("message") or "未获取到 API Token"))
        self.token = tok
        return tok

    def poll(self, since_id: int = 0, state_rev: int = 0, limit: int = 50, timeout: float = 8.0) -> dict[str, Any]:
        qs = urllib_parse.urlencode(
            {
                "since_id": max(0, int(since_id or 0)),
                "state_rev": max(0, int(state_rev or 0)),
                "limit": max(1, min(200, int(limit or 50))),
            }
        )
        return self._request(f"/api/sync/poll?{qs}", timeout=timeout)

    def fetch_hub(self, timeout: float = 10.0) -> dict[str, Any]:
        return self._request("/api/sync/hub", timeout=timeout)

    def get_state(self, timeout: float = 8.0) -> dict[str, Any]:
        res = self._request("/api/sync/state", timeout=timeout)
        return dict(res.get("state") or {})

    def push_state(
        self,
        state: dict[str, Any],
        base_revision: int = 0,
        force: bool = False,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        return self._request(
            "/api/sync/state",
            method="POST",
            payload={
                "base_revision": max(0, int(base_revision or 0)),
                "force": bool(force),
                "source": "desktop",
                "state": state,
            },
            timeout=timeout,
        )

    def ask_ai(self, question: str, timeout: float = 45.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/ask",
            method="POST",
            payload={"question": str(question or "").strip()},
            timeout=timeout,
        )

    def trigger_screener(self, push: bool = False, timeout: float = 45.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/screener",
            method="POST",
            payload={"push": bool(push)},
            timeout=timeout,
        )

    def trigger_nightly_review(self, push: bool = False, timeout: float = 90.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/nightly-review",
            method="POST",
            payload={"push": bool(push)},
            timeout=timeout,
        )
