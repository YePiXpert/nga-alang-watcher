"""服务端出站 URL 安全校验、防 SSRF、日志脱敏与标的代码校验（零第三方依赖）。"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
from typing import Any, Sequence
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from core import market_data

_ORIG_URLOPEN = urllib_request.urlopen

_CLOUD_METADATA_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)

_SENSITIVE_URL_RE = re.compile(
    r"(https?://[^/\s]+/)([^\s?#]{6,})",
    flags=re.IGNORECASE,
)

FEISHU_HOSTS = ("open.feishu.cn", "open.larksuite.com")
DINGTALK_HOSTS = ("oapi.dingtalk.com",)
WECOM_HOSTS = ("qyapi.weixin.qq.com",)
SERVERCHAN_HOST_SUFFIXES = (".max.ft07.com", ".push.ft07.com", "sctapi.ftqq.com")


def sanitize_text_for_log(text: str) -> str:
    """脱敏日志或异常里的 URL 路径密钥 / query token / Bearer 凭据。"""
    s = str(text or "")
    s = re.sub(r"(Bearer\s+)[^\s\"']+", r"\1***", s, flags=re.IGNORECASE)
    s = re.sub(r"([?&](?:access_token|key|token|secret)=)[^&\s\"']+", r"\1***", s, flags=re.IGNORECASE)
    s = _SENSITIVE_URL_RE.sub(lambda m: f"{m.group(1)}***", s)
    return s


def _is_host_allowed(host: str, allowed_hosts: Sequence[str]) -> bool:
    h = host.lower().rstrip(".")
    for pat in allowed_hosts:
        p = pat.lower().rstrip(".")
        if p.startswith("."):
            if h.endswith(p) and len(h) > len(p):
                return True
        elif h == p:
            return True
    return False


def _check_ip_allowed(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> None:
    for net in _CLOUD_METADATA_NETS:
        if ip_obj in net:
            raise ValueError(f"禁止访问云元数据或链路本地地址：{ip_obj}")
    if ip_obj.is_unspecified or ip_obj.is_multicast:
        raise ValueError(f"禁止访问保留地址：{ip_obj}")
    if not allow_private and (ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_reserved):
        raise ValueError(f"禁止访问内网或回环地址：{ip_obj}")


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] | None = None,
    allow_http: bool = False,
    allow_private: bool = False,
    resolve_dns: bool = False,
) -> str:
    """校验出站 URL 合法性：禁用 file:///ftp:// 等非 HTTP 协议、拦截云元数据与未授权内网 SSRF。"""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("URL 不能为空")
    parsed = urllib_parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        raise ValueError(f"不支持的 URL 协议：{scheme or '(空)'}（仅允许 {'/'.join(allowed_schemes)}）")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL 缺少有效主机名")
    if parsed.username or parsed.password:
        raise ValueError("URL 不允许内嵌用户名或密码")

    if allowed_hosts and not _is_host_allowed(host, allowed_hosts):
        raise ValueError(f"目标域名 {host} 不在允许列表内")

    if host in ("metadata.google.internal", "metadata", "instance-data"):
        raise ValueError(f"禁止访问云元数据域名：{host}")

    # 直接检查 IP 字面量
    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(host)
        is_ip_literal = True
        _check_ip_allowed(ip_obj, allow_private=allow_private)
    except ValueError as exc:
        if is_ip_literal:
            raise exc
        if not allow_private and host in ("localhost", "localhost.localdomain"):
            raise ValueError("禁止访问 localhost 地址")

    if resolve_dns and not is_ip_literal:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                _check_ip_allowed(ipaddress.ip_address(addr), allow_private=allow_private)
            except ValueError as exc:
                raise ValueError(f"域名 {host} 解析到受限地址：{exc}") from exc

    return raw


class _SafeRedirectHandler(urllib_request.HTTPRedirectHandler):
    """重定向前重新校验目标 URL，且跨站重定向时自动剥离敏感认证头。"""

    def __init__(
        self,
        *,
        allowed_hosts: Sequence[str] | None = None,
        allow_http: bool = False,
        allow_private: bool = False,
    ) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._allow_http = allow_http
        self._allow_private = allow_private

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_outbound_url(
            newurl,
            allowed_hosts=self._allowed_hosts,
            allow_http=self._allow_http,
            allow_private=self._allow_private,
            resolve_dns=True,
        )
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = (urllib_parse.urlparse(req.full_url).hostname or "").lower()
            new_host = (urllib_parse.urlparse(newurl).hostname or "").lower()
            if old_host != new_host:
                for hdr in ("Authorization", "X-API-Token", "Cookie"):
                    # Request 按 str.capitalize() 存头名，不转换就删不掉 X-API-Token
                    new_req.remove_header(hdr.capitalize())
        return new_req


def safe_urlopen(
    req: urllib_request.Request,
    *,
    timeout: float = 10.0,
    allowed_hosts: Sequence[str] | None = None,
    allow_http: bool = False,
    allow_private: bool = False,
    urlopen_fn: Any = None,
) -> Any:
    """带协议白名单、防 SSRF DNS 检查与安全重定向的出站请求封装（兼容测试 mock urlopen）。"""
    fn = urlopen_fn if urlopen_fn is not None else urllib_request.urlopen
    is_mocked = fn is not _ORIG_URLOPEN
    validate_outbound_url(
        req.full_url,
        allowed_hosts=allowed_hosts,
        allow_http=allow_http,
        allow_private=allow_private,
        resolve_dns=not is_mocked,
    )
    if is_mocked:
        return fn(req, timeout=timeout)

    opener = urllib_request.OpenerDirector()
    for handler in (
        urllib_request.ProxyHandler(),
        urllib_request.HTTPHandler(),
        urllib_request.HTTPSHandler(),
        _SafeRedirectHandler(
            allowed_hosts=allowed_hosts,
            allow_http=allow_http,
            allow_private=allow_private,
        ),
        urllib_request.HTTPDefaultErrorHandler(),
        # 缺少它时 4xx/5xx 会被当成正常响应返回，上面的重定向检查也不会触发
        urllib_request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener.open(req, timeout=timeout)


def _json_error_message(body: str) -> str:
    """从常见的 JSON 错误体中取出说明文字（error.message / message / msg / errmsg）。"""
    try:
        obj = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    for value in (err.get("message") if isinstance(err, dict) else err, obj.get("message"), obj.get("msg"), obj.get("errmsg")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def extract_http_error_detail(exc: Exception) -> str:
    """提取 HTTPError 响应体关键信息并做凭据脱敏。"""
    if isinstance(exc, urllib_error.HTTPError):
        body = ""
        try:
            raw = exc.read(4096)
            body = raw.decode("utf-8", errors="replace").strip()
            body = _json_error_message(body) or body
        except Exception:
            body = ""
        detail = f"HTTP {exc.code}: {body[:220]}" if body else f"HTTP {exc.code}: {exc.reason}"
        return sanitize_text_for_log(detail)
    return sanitize_text_for_log(str(exc))


def validate_stock_code(raw: str) -> str:
    """严格校验并返回 sh/sz/bj + 6位数字 标的代码。"""
    return market_data.normalize_a_share_code(str(raw or "").strip())
