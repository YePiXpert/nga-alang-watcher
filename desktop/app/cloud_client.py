"""云端大脑（VPS）HTTP/JSON 轻量客户端：纯 Python 标准库，无 QtNetwork 依赖，防跨站重定向令牌外泄。"""

from __future__ import annotations

import json
import socket
import ssl
import zlib
from typing import Any, Optional
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ORIG_URLOPEN = urllib_request.urlopen
_MAX_BODY_BYTES = 32 * 1024 * 1024


class CloudApiError(RuntimeError):
    """云端接口调用失败（附带 HTTP 状态码便于识别 401/409）。"""

    def __init__(self, message: str, status: int = 0, payload: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.payload = payload if isinstance(payload, dict) else {}


class _SafeCloudRedirectHandler(urllib_request.HTTPRedirectHandler):
    """禁止 HTTPS->HTTP 降级重定向，且跨站重定向时自动剥离敏感认证头。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        old_p = urllib_parse.urlparse(req.full_url)
        new_p = urllib_parse.urlparse(newurl)
        if new_p.scheme not in ("https", "http"):
            raise CloudApiError(f"拒绝不安全的重定向协议：{new_p.scheme}")
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise CloudApiError("拒绝 HTTPS 到 HTTP 的降级重定向")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and (old_p.netloc or "").lower() != (new_p.netloc or "").lower():
            for hdr in ("X-API-Token", "Authorization", "Cookie"):
                # Request 按 str.capitalize() 存头名，不转换就删不掉 X-API-Token
                new_req.remove_header(hdr.capitalize())
        return new_req


def _read_text(resp: Any) -> str:
    """读取响应正文，服务器压缩过的自动解开。"""
    raw = resp.read()
    headers = getattr(resp, "headers", None)
    if headers is not None and str(headers.get("Content-Encoding") or "").strip().lower() == "gzip":
        raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, _MAX_BODY_BYTES)
    return raw.decode("utf-8", errors="replace")


def _plain_reason(exc: Any) -> str:
    """把底层网络异常说成人话；认不出的保留原文。"""
    reason = getattr(exc, "reason", None) or exc
    for kinds, text in (
        ((TimeoutError, socket.timeout), "等待超时，服务器没有及时回应"),
        (ConnectionRefusedError, "服务器拒绝连接，检查端口，或服务是否在运行"),
        (ConnectionError, "连接中断"),
        (socket.gaierror, "找不到这个地址，检查域名或本机网络"),
        (ssl.SSLCertVerificationError, "服务器证书校验不通过"),
        (ssl.SSLError, "加密连接失败，检查地址开头是 http 还是 https"),
        (json.JSONDecodeError, "返回的不是监控后台的数据，检查地址"),
    ):
        if isinstance(reason, kinds):
            return text
    return str(reason)


def _build_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class CloudClient:
    """带浏览器 User-Agent（穿透反代）与 X-API-Token 鉴权的协同终端客户端。"""

    def __init__(self, base_url: str, token: str = "") -> None:
        self.base_url = self._norm_url(base_url)
        self.token = str(token or "").strip()

    @staticmethod
    def _norm_url(raw: str) -> str:
        u = str(raw or "").strip().rstrip("/")
        if not u:
            return ""
        if "://" not in u:
            u = "https://" + u
        parsed = urllib_parse.urlparse(u)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            return ""
        return u

    def configure(self, base_url: str, token: str = "") -> None:
        self.base_url = self._norm_url(base_url)
        self.token = str(token or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.token)

    def _open(self, req: urllib_request.Request, timeout: float) -> Any:
        if urllib_request.urlopen is not _ORIG_URLOPEN:
            return urllib_request.urlopen(req, timeout=timeout)
        opener = urllib_request.OpenerDirector()
        for handler in (
            urllib_request.ProxyHandler(),
            urllib_request.HTTPHandler(),
            urllib_request.HTTPSHandler(context=_build_tls_context()),
            _SafeCloudRedirectHandler(),
            urllib_request.HTTPDefaultErrorHandler(),
            # 缺少它时 401（令牌失效）与 409（版本冲突）会被当成成功
            urllib_request.HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        return opener.open(req, timeout=timeout)

    def _request(
        self,
        path: str,
        method: str = "GET",
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 8.0,
        auth: bool = True,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise CloudApiError("未配置合法的云端地址（需 http:// 或 https://）")
        parsed_base = urllib_parse.urlparse(self.base_url)
        if parsed_base.scheme == "http" and (parsed_base.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            # 允许自建明文 HTTP 但不静默跨站转发；生产建议 HTTPS
            pass
        url = self.base_url + path
        headers: dict[str, str] = {
            "User-Agent": _BROWSER_UA,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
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
            with self._open(req, timeout=timeout) as resp:
                raw = _read_text(resp)
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {"ok": True}
        except CloudApiError:
            raise
        except urllib_error.HTTPError as exc:
            try:
                err_obj = json.loads(_read_text(exc))
            except Exception:
                err_obj = {}
            err_obj = err_obj if isinstance(err_obj, dict) else {}
            plain = "服务器出错" if exc.code >= 500 else "请求没有成功，检查地址"
            raise CloudApiError(str(err_obj.get("message") or f"{plain}（{exc.code}）"), status=exc.code, payload=err_obj) from exc
        except Exception as exc:
            raise CloudApiError(f"连接失败：{_plain_reason(exc)}") from exc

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

    def ask_ai(self, question: str, timeout: float = 60.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/ask",
            method="POST",
            payload={"question": str(question or "").strip()},
            timeout=timeout,
        )

    def trigger_screener(self, push: bool = False, timeout: float = 90.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/screener",
            method="POST",
            payload={"push": bool(push)},
            timeout=timeout,
        )

    def trigger_nightly_review(self, push: bool = False, timeout: float = 210.0) -> dict[str, Any]:
        return self._request(
            "/api/sentinel/nightly-review",
            method="POST",
            payload={"push": bool(push)},
            timeout=timeout,
        )

    def refresh_crowd(self, timeout: float = 25.0) -> dict[str, Any]:
        return self._request(
            "/api/crowd/refresh",
            method="POST",
            payload={},
            timeout=timeout,
        )
