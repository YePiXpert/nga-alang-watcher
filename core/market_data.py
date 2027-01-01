"""A股（沪/深/北交所及场内ETF）统一多源免费行情与技术指标核心（零 UI 依赖）。"""

from __future__ import annotations

import gzip
import http.client
import json
import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib import request as urllib_request
from urllib.parse import urlsplit

BEIJING_TZ = timezone(timedelta(hours=8))
SLOT_LUNCH = 120
SLOT_CLOSE = 241

# 支持的大盘指数列表：(规范代码, 展示简称, 素色隐蔽代号)
AVAILABLE_INDICES: List[Tuple[str, str, str]] = [
    ("sh000001", "上证", "SH"),
    ("sz399001", "深证", "SZ"),
    ("sz399006", "创业", "CY"),
    ("sh000688", "科创", "KC"),
    ("sh000300", "300", "HS"),
    ("sh000852", "1000", "1K"),
    ("bj899050", "北证", "BJ"),
]
INDEX_LABEL_MAP: Dict[str, Tuple[str, str]] = {c: (name, stealth) for c, name, stealth in AVAILABLE_INDICES}
DEFAULT_INDICES: List[str] = ["sh000001", "sz399001", "sz399006"]

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _HttpStatusError(RuntimeError):
    """非 200 HTTP 状态码异常，不触发长连接断链重试。"""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = int(status)


class _KeepAliveHostClient:
    """线程隔离的 HTTPS Keep-Alive 长连接客户端：无全局锁争用、支持代理回退与超时同步。"""

    def __init__(self, host: str, referer: str) -> None:
        self._host = host
        self._referer = referer
        self._local = threading.local()

    def _close_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @staticmethod
    def _unpack(resp: Any, data: bytes, compressed: bool) -> bytes:
        return gzip.decompress(data) if compressed and resp.headers.get("Content-Encoding") == "gzip" else data

    def _has_https_proxy(self) -> bool:
        try:
            proxies = urllib_request.getproxies()
        except Exception:
            return False
        return bool(proxies.get("https") or proxies.get("all"))

    def get_bytes(self, path: str, timeout: float = 3.5, compressed: bool = False) -> bytes:
        headers = {
            "User-Agent": _DEFAULT_UA,
            "Referer": self._referer,
            "Connection": "keep-alive",
        }
        if compressed:
            headers["Accept-Encoding"] = "gzip"
        if self._has_https_proxy():
            req = urllib_request.Request(
                f"https://{self._host}{path}",
                headers={**headers, "Connection": "close"},
                method="GET",
            )
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                return self._unpack(resp, resp.read(), compressed)

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn = getattr(self._local, "conn", None)
            reused = conn is not None
            try:
                if conn is None:
                    conn = http.client.HTTPSConnection(self._host, timeout=timeout)
                    self._local.conn = conn
                else:
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.status != 200:
                    if resp.status >= 500:
                        self._close_conn()
                    raise _HttpStatusError(resp.status)
                return self._unpack(resp, data, compressed)
            except _HttpStatusError:
                raise
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self._close_conn()
                if not reused and attempt >= 1:
                    break
        assert last_exc is not None
        raise last_exc


_TENCENT_CLIENT = _KeepAliveHostClient("qt.gtimg.cn", "https://gu.qq.com/")
_SINA_CLIENT = _KeepAliveHostClient("hq.sinajs.cn", "https://finance.sina.com.cn/")
# 彻底弃用易 501 的 web.ifzq.gtimg.cn，统一走 ifzq.gtimg.cn（主）+ proxy.finance.qq.com（备）
_IFZQ_CLIENT = _KeepAliveHostClient("ifzq.gtimg.cn", "https://gu.qq.com/")
_QQ_PROXY_CLIENT = _KeepAliveHostClient("proxy.finance.qq.com", "https://gu.qq.com/")
_SEARCH_CLIENT = _KeepAliveHostClient("smartbox.gtimg.cn", "https://gu.qq.com/")

_URL_CLIENTS_LOCK = threading.Lock()
_URL_CLIENTS: Dict[str, _KeepAliveHostClient] = {"ifzq.gtimg.cn": _IFZQ_CLIENT}


def fetch_bytes(url: str, timeout: float = 6.0) -> bytes:
    """取一个腾讯行情网址，压缩着传。同一个线程接连取同一家只握一次手：离国内远的机器，握一次手就要一秒。"""
    parts = urlsplit(url)
    with _URL_CLIENTS_LOCK:
        client = _URL_CLIENTS.setdefault(parts.netloc, _KeepAliveHostClient(parts.netloc, "https://gu.qq.com/"))
    return client.get_bytes(f"{parts.path}?{parts.query}" if parts.query else parts.path, timeout=timeout, compressed=True)


# 短周期负缓存：避免自选里有退市/无效代码时每 2 秒触发一次新浪兜底请求
_MISSING_QUOTE_LOCK = threading.Lock()
_MISSING_QUOTE_UNTIL: Dict[str, float] = {}
_MISSING_QUOTE_TTL_SEC = 300.0
_QUOTE_BATCH_SIZE = 50

# 显式前缀匹配：sh600519 / 600519.SH / SH600519 等
_PREFIX_CODE_RE = re.compile(r"^(sh|sz|bj)[._-]?(\d{6})$", re.IGNORECASE)
_SUFFIX_CODE_RE = re.compile(r"^(\d{6})[._-]?(sh|sz|bj)$", re.IGNORECASE)
_DIGITS_ONLY_RE = re.compile(r"^(\d{6})$")


@dataclass
class Quote:
    """单只证券实时行情数据。"""

    code: str  # 规范化代码，如 sh600519
    raw_code: str  # 6位数字代码，如 600519
    name: str  # 证券简称
    price: float  # 有效最新价（未开盘/停牌为0时回退昨收）
    prev_close: float  # 昨收价
    open_price: float  # 今开价
    change: float  # 涨跌额
    change_pct: float  # 涨跌幅（%）
    precision: int = 2  # 展示小数位（ETF/基金通常为3，股票为2）
    updated_at: str = ""  # 行情时间戳
    is_suspended: bool = False  # 是否停牌或尚未撮合成交
    source: str = "tencent"  # 行情来源
    high: float = 0.0  # 最高
    low: float = 0.0  # 最低
    volume: float = 0.0  # 成交量（手）
    amount: float = 0.0  # 成交额（元）
    turnover: float = 0.0  # 换手率（%）
    volume_ratio: float = 0.0  # 量比（对比近5日同期均量）
    limit_up: float = 0.0  # 涨停价（指数为 0）
    limit_down: float = 0.0  # 跌停价
    date: str = ""  # 行情日期 YYYY-MM-DD
    chg_5d: Optional[float] = None  # 近 5 日涨跌幅（%），备用源不提供
    chg_20d: Optional[float] = None  # 近 20 日
    chg_ytd: Optional[float] = None  # 今年以来
    buy_lots: Optional[float] = None  # 外盘：主动买成交量（手），备用源不提供
    sell_lots: Optional[float] = None  # 内盘：主动卖成交量（手）


def normalize_a_share_code(raw: str) -> str:
    """将用户输入的A股/ETF代码规范化为 `sh/sz/bj + 6位数字` 格式。"""
    text = raw.strip().replace(" ", "")
    if not text:
        raise ValueError("股票代码不能为空")

    m = _PREFIX_CODE_RE.match(text)
    if m:
        return f"{m.group(1).lower()}{m.group(2)}"

    m = _SUFFIX_CODE_RE.match(text)
    if m:
        return f"{m.group(2).lower()}{m.group(1)}"

    m = _DIGITS_ONLY_RE.match(text)
    if not m:
        raise ValueError(f"无法识别的A股代码: {raw}")

    digits = m.group(1)
    market = infer_a_share_market(digits)
    return f"{market}{digits}"


def normalize_code_loose(raw: str) -> str:
    """宽松规范化代码：允许无法识别时返回清洗后的小写串或空串。"""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    try:
        return normalize_a_share_code(s)
    except ValueError:
        return s if re.match(r"^[a-z0-9]{4,12}$", s) else ""


def infer_a_share_market(digits: str) -> str:
    """根据6位数字代码规则推断所属交易所（sh / sz / bj）。"""
    if digits.startswith(("920", "8", "4")):
        return "bj"
    if digits.startswith(("110", "111", "113", "118")):
        return "sh"
    if digits.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


def is_etf_or_fund(code: str) -> bool:
    """判断是否为场内 ETF / LOF / 封闭式基金（报价精度通常为3位小数）。"""
    c = code.lower()
    if c.startswith(("sh50", "sh51", "sh52", "sh56", "sh58")):
        return True
    if c.startswith(("sz15", "sz16", "sz18")):
        return True
    return False


def _detect_precision(code: str, *raw_price_strs: str) -> int:
    """根据证券类型与原始报价字符串推断展示小数位。"""
    if is_etf_or_fund(code):
        return 3
    for s in raw_price_strs:
        s = s.strip()
        if "." in s:
            frac = s.split(".", 1)[1].rstrip("0")
            if len(frac) >= 3:
                return 3
    return 2


def _to_beijing_dt(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(BEIJING_TZ)
    return now.replace(tzinfo=BEIJING_TZ) if now.tzinfo is None else now.astimezone(BEIJING_TZ)


def get_market_status(now: Optional[datetime] = None) -> Tuple[str, bool]:
    """返回当前 A 股市场界面状态文本及是否处于正式交易/竞价活跃期（精确到秒）。"""
    dt = _to_beijing_dt(now)
    if dt.weekday() >= 5:
        return "休市", False

    hms = dt.hour * 10000 + dt.minute * 100 + dt.second
    if hms < 91500:
        return "未开盘", False
    if 91500 <= hms < 92500:
        return "竞价中", True
    if 92500 <= hms < 93000:
        return "待开盘", False
    if 93000 <= hms <= 113000:
        return "交易中", True
    if 113000 < hms < 130000:
        return "午休", False
    if 130000 <= hms <= 150000:
        return "交易中", True
    return "已收盘", False


def is_continuous_trading(now: Optional[datetime] = None) -> bool:
    """是否处于 A 股连续竞价正式交易时段（不含 09:15-09:25 虚拟集合竞价与午休）。"""
    dt = _to_beijing_dt(now)
    if dt.weekday() >= 5:
        return False
    hms = dt.hour * 10000 + dt.minute * 100 + dt.second
    return (93000 <= hms <= 113000) or (130000 <= hms <= 150000)


def should_poll_quotes_fast(now: Optional[datetime] = None) -> bool:
    """后台是否应按高频刷新行情（含早盘集合竞价与收盘 30 秒补抓窗口）。"""
    dt = _to_beijing_dt(now)
    if dt.weekday() >= 5:
        return False

    hms = dt.hour * 10000 + dt.minute * 100 + dt.second
    return (91500 <= hms <= 113030) or (125955 <= hms <= 150030)


_HOLIDAY_RECHECK_SEC = 600.0  # 认定休市以后，隔这么久再核对一次
_HOLIDAY_RETRY_SEC = 60.0  # 行情没取全，隔这么久再问
_HOLIDAY_LOCK = threading.Lock()
_HOLIDAY: Dict[str, Any] = {"day": "", "closed": None, "again": 0.0}  # closed：None 还不知道，False 开市，True 休市


def _today() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")


def _index_day(fetch: Callable[..., Dict[str, "Quote"]]) -> str:
    """这家行情源的上证指数停在哪天；没取到、日期不像话都返回空串。"""
    try:
        quote = fetch(["sh000001"], timeout=3.5).get("sh000001")
    except Exception:
        return ""
    return quote.date if quote and re.fullmatch(r"20\d\d-\d\d-\d\d", quote.date) else ""


def is_market_holiday(now: Optional[datetime] = None) -> bool:
    """今天是不是工作日里的休市日（元旦、春节这类）。看上证指数的行情停在哪天，不用每年维护日历。

    两家行情源都还停在以前才算休市。拿不准就当开市，宁可多推也不漏推：09:35 以前、行情没取全、
    问的不是今天（行情只答得出今天），都返回 False。周末也返回 False，由各处自己判断。
    """
    dt = _to_beijing_dt(now)
    day = dt.strftime("%Y-%m-%d")
    if dt.weekday() >= 5 or dt.hour * 100 + dt.minute < 935 or day != _today():
        return False
    with _HOLIDAY_LOCK:
        if _HOLIDAY["day"] != day:
            _HOLIDAY.update(day=day, closed=None, again=0.0)
        if _HOLIDAY["closed"] is not False and time.monotonic() >= _HOLIDAY["again"]:
            days = [_index_day(fetch_quotes_tencent)]
            if days[0] < day:
                days.append(_index_day(fetch_quotes_sina))
            if max(days) >= day:
                _HOLIDAY["closed"] = False  # 开市了，当天不用再问
            elif all(days):
                _HOLIDAY.update(closed=True, again=time.monotonic() + _HOLIDAY_RECHECK_SEC)
            else:
                _HOLIDAY["again"] = time.monotonic() + _HOLIDAY_RETRY_SEC  # 原来怎么认定的，先不变
        return bool(_HOLIDAY["closed"])


def _safe_float(val: str, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _parse_json_with_prefix(raw_bytes: bytes) -> dict[str, Any]:
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    if raw_text and not raw_text.startswith("{"):
        brace_idx = raw_text.find("{")
        eq_idx = raw_text.find("=")
        if eq_idx != -1 and (brace_idx == -1 or eq_idx < brace_idx):
            raw_text = raw_text[eq_idx + 1 :].lstrip()
    raw_text = raw_text.rstrip("; \t\r\n")
    data = json.loads(raw_text)
    return data if isinstance(data, dict) else {}


def _fetch_json_with_fallback(
    urls: Tuple[str, ...],
    timeout: float = 5.0,
    opener: Any = None,
    validator: Optional[Callable[[dict[str, Any]], bool]] = None,
) -> dict[str, Any]:
    """按顺序请求多个 JSON 接口（兼容前导 JS 变量），支持校验有效载荷后再短路返回。"""
    open_fn = opener or urllib_request.urlopen
    last_exc: Optional[Exception] = None
    last_data: Optional[dict[str, Any]] = None
    for url in urls:
        req = urllib_request.Request(
            url,
            headers={
                "User-Agent": _DEFAULT_UA,
                "Referer": "https://gu.qq.com/",
                "Connection": "close",
            },
            method="GET",
        )
        try:
            with open_fn(req, timeout=timeout) as resp:
                data = _parse_json_with_prefix(resp.read())
            last_data = data
            if validator is None or validator(data):
                return data
        except Exception as exc:
            last_exc = exc
    if last_data is not None:
        return last_data
    if last_exc is not None:
        raise last_exc
    return {}


def fetch_quotes_tencent(codes: List[str], timeout: float = 3.5) -> Dict[str, Quote]:
    """通过腾讯财经接口批量拉取实时行情（分批 + Keep-Alive 复用连接）。"""
    if not codes:
        return {}

    result: Dict[str, Quote] = {}
    for start in range(0, len(codes), _QUOTE_BATCH_SIZE):
        batch = codes[start : start + _QUOTE_BATCH_SIZE]
        query = ",".join(batch)
        raw_bytes = _TENCENT_CLIENT.get_bytes(f"/q={query}", timeout=timeout)
        text = raw_bytes.decode("gb18030", errors="replace")

        for line in text.splitlines():
            line = line.strip()
            if not line or not line.startswith("v_") or '="' not in line:
                continue
            left, right = line.split('="', 1)
            code = left[2:].lower()
            payload = right.rstrip('";')
            if not payload:
                continue

            parts = payload.split("~")
            if len(parts) < 35:
                continue

            name = parts[1].strip()
            raw_code = parts[2].strip() or code[2:]
            price_str = parts[3].strip()
            prev_close_str = parts[4].strip()
            open_str = parts[5].strip()

            raw_price = _safe_float(price_str)
            prev_close = _safe_float(prev_close_str)
            open_price = _safe_float(open_str)

            is_suspended = False
            if raw_price <= 0 and prev_close > 0:
                price = prev_close
                is_suspended = True
                change = 0.0
                change_pct = 0.0
            else:
                price = raw_price
                if prev_close > 0:
                    change = price - prev_close
                    change_pct = (change / prev_close) * 100.0
                else:
                    change = _safe_float(parts[31])
                    change_pct = _safe_float(parts[32])

            ts = parts[30].strip() if len(parts) > 30 else ""
            if len(ts) == 14 and ts.isdigit():
                updated_at = f"{ts[8:10]}:{ts[10:12]}:{ts[12:14]}"
            else:
                updated_at = datetime.now(BEIJING_TZ).strftime("%H:%M:%S")

            precision = _detect_precision(code, price_str, prev_close_str)

            def _f(idx: int) -> float:
                return max(0.0, _safe_float(parts[idx])) if len(parts) > idx else 0.0

            def _pct(idx: int) -> Optional[float]:
                return _safe_float(parts[idx]) if len(parts) > idx and parts[idx].strip() else None

            result[code] = Quote(
                code=code,
                raw_code=raw_code,
                name=name,
                price=price,
                prev_close=prev_close,
                open_price=open_price,
                change=change,
                change_pct=change_pct,
                precision=precision,
                updated_at=updated_at,
                is_suspended=is_suspended,
                source="tencent",
                high=_f(33),
                low=_f(34),
                volume=_f(36),
                amount=_f(37) * 10000.0,
                turnover=_f(38),
                volume_ratio=_f(49),
                limit_up=_f(47),
                limit_down=_f(48),
                date=f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) == 14 and ts.isdigit() else "",
                chg_5d=_pct(63),
                chg_20d=_pct(70),
                chg_ytd=_pct(62),
                buy_lots=_pct(7),
                sell_lots=_pct(8),
            )

    return result


def fetch_quotes_sina(codes: List[str], timeout: float = 3.5) -> Dict[str, Quote]:
    """通过新浪财经接口批量拉取实时行情（分批 + Keep-Alive 备用源）。"""
    if not codes:
        return {}

    result: Dict[str, Quote] = {}
    for start in range(0, len(codes), _QUOTE_BATCH_SIZE):
        batch = codes[start : start + _QUOTE_BATCH_SIZE]
        query = ",".join(batch)
        raw_bytes = _SINA_CLIENT.get_bytes(f"/list={query}", timeout=timeout)
        text = raw_bytes.decode("gb18030", errors="replace")

        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("var hq_str_") or '="' not in line:
                continue
            left, right = line.split('="', 1)
            code = left.replace("var hq_str_", "", 1).lower()
            payload = right.rstrip('";')
            if not payload:
                continue

            parts = payload.split(",")
            if len(parts) < 4:
                continue

            name = parts[0].strip()
            open_price = _safe_float(parts[1])
            prev_close_str = parts[2].strip()
            price_str = parts[3].strip()

            prev_close = _safe_float(prev_close_str)
            raw_price = _safe_float(price_str)

            is_suspended = False
            if raw_price <= 0 and prev_close > 0:
                price = prev_close
                is_suspended = True
                change = 0.0
                change_pct = 0.0
            else:
                price = raw_price
                if prev_close > 0:
                    change = price - prev_close
                    change_pct = (change / prev_close) * 100.0
                else:
                    change = 0.0
                    change_pct = 0.0

            updated_at = (
                parts[31].strip()
                if len(parts) > 31 and parts[31].strip()
                else datetime.now(BEIJING_TZ).strftime("%H:%M:%S")
            )
            precision = _detect_precision(code, price_str, prev_close_str)
            raw_vol = _safe_float(parts[8]) if len(parts) > 8 else 0.0
            # 新浪沪市指数成交量原字段即为手，其余证券为股（需除以 100）
            vol_lots = raw_vol if (code.startswith("sh") and code in INDEX_LABEL_MAP) else (raw_vol / 100.0)
            result[code] = Quote(
                code=code,
                raw_code=code[2:],
                name=name,
                price=price,
                prev_close=prev_close,
                open_price=open_price,
                change=change,
                change_pct=change_pct,
                precision=precision,
                updated_at=updated_at,
                is_suspended=is_suspended,
                source="sina",
                high=_safe_float(parts[4]) if len(parts) > 4 else 0.0,
                low=_safe_float(parts[5]) if len(parts) > 5 else 0.0,
                volume=vol_lots,
                amount=_safe_float(parts[9]) if len(parts) > 9 else 0.0,
                date=parts[30].strip() if len(parts) > 30 else "",
            )

    return result


@dataclass
class IntradayPoint:
    """单分钟分时数据点。"""

    time_str: str  # HH:MM
    price: float
    avg_price: Optional[float] = None
    volume: float = 0.0  # 本分钟新增成交量（手）
    amount: float = 0.0  # 本分钟新增成交额（元）
    cum_amount: float = 0.0  # 截至本分钟累计成交额（元）


@dataclass
class IntradayData:
    """单只股票或指数当日分时走势数据。"""

    code: str
    name: str
    date: str
    prev_close: float
    points: List[IntradayPoint] = field(default_factory=list)
    high_price: float = 0.0
    low_price: float = 0.0
    precision: int = 2
    is_index: bool = False


def parse_intraday_payload(code: str, payload: dict) -> Optional[IntradayData]:
    """解析腾讯分时 JSON 响应为 IntradayData（含每分钟新增成交量与成交额）。"""
    norm = normalize_a_share_code(code)
    stock_node = (payload.get("data") or {}).get(norm)
    if not isinstance(stock_node, dict):
        return None

    minute_node = stock_node.get("data") or {}
    raw_lines = minute_node.get("data") or []
    trade_date = str(minute_node.get("date") or "")
    if len(trade_date) == 8 and trade_date.isdigit():
        trade_date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"

    qt_arr = (stock_node.get("qt") or {}).get(norm) or []
    name = str(qt_arr[1]).strip() if len(qt_arr) > 1 else norm
    prev_close = _safe_float(str(qt_arr[4])) if len(qt_arr) > 4 else 0.0
    is_idx = norm in INDEX_LABEL_MAP
    precision = 2 if is_idx else _detect_precision(norm, str(qt_arr[3]) if len(qt_arr) > 3 else "")

    points: List[IntradayPoint] = []
    high_p = 0.0
    low_p = 0.0
    prev_cum_vol = 0.0
    prev_cum_amt = 0.0

    for row in raw_lines:
        parts = str(row).split()
        if len(parts) < 2:
            continue
        hhmm = parts[0]
        time_str = f"{hhmm[:2]}:{hhmm[2:]}" if len(hhmm) == 4 else hhmm
        price = _safe_float(parts[1])
        if price <= 0:
            continue

        cum_vol = max(0.0, _safe_float(parts[2])) if len(parts) >= 3 else 0.0
        cum_amt = max(0.0, _safe_float(parts[3])) if len(parts) >= 4 else 0.0
        min_vol = max(0.0, cum_vol - prev_cum_vol) if cum_vol > 0 else 0.0
        min_amt = max(0.0, cum_amt - prev_cum_amt) if cum_amt > 0 else 0.0
        if cum_vol > prev_cum_vol:
            prev_cum_vol = cum_vol
        if cum_amt > prev_cum_amt:
            prev_cum_amt = cum_amt

        avg_price: Optional[float] = None
        if not is_idx and cum_vol > 0 and cum_amt > 0:
            candidate = cum_amt / (cum_vol * 100.0)
            if price * 0.7 <= candidate <= price * 1.3:
                avg_price = candidate

        if high_p == 0.0 or price > high_p:
            high_p = price
        if low_p == 0.0 or price < low_p:
            low_p = price
        points.append(
            IntradayPoint(
                time_str=time_str,
                price=price,
                avg_price=avg_price,
                volume=min_vol,
                amount=min_amt,
                cum_amount=cum_amt,
            )
        )

    if not points:
        return None
    if prev_close <= 0:
        prev_close = points[0].price

    return IntradayData(
        code=norm,
        name=name,
        date=trade_date,
        prev_close=prev_close,
        points=points,
        high_price=high_p,
        low_price=low_p,
        precision=precision,
        is_index=is_idx,
    )


def fetch_intraday_minute(code: str, timeout: float = 4.0) -> Optional[IntradayData]:
    """抓取个股或大盘指数当日实时分时曲线（ifzq 主源 + proxy 备源，已清除 web.ifzq）。"""
    norm = normalize_a_share_code(code)
    path_main = f"/appstock/app/minute/query?code={norm}"
    path_bak = f"/ifzqgtimg/appstock/app/minute/query?_var=&code={norm}"
    try:
        raw_bytes = _IFZQ_CLIENT.get_bytes(path_main, timeout=timeout)
        payload = _parse_json_with_prefix(raw_bytes)
        res = parse_intraday_payload(norm, payload)
        if res is not None:
            return res
    except Exception:
        pass
    raw_bytes = _QQ_PROXY_CLIENT.get_bytes(path_bak, timeout=timeout)
    return parse_intraday_payload(norm, _parse_json_with_prefix(raw_bytes))


def hhmm_to_slot(time_str: str) -> Optional[int]:
    """把 '0930' / '09:30' / '09:30:12' 换算成 A 股分钟槽位 0..241。"""
    s = (time_str or "").strip()
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        if len(parts) < 2:
            return None
        try:
            hh, mm = int(parts[0]), int(parts[1])
        except ValueError:
            return None
    elif len(s) >= 4 and s[:4].isdigit():
        hh, mm = int(s[:2]), int(s[2:4])
    else:
        return None
    minutes = hh * 60 + mm
    if minutes <= 9 * 60 + 30:
        return 0
    if minutes <= 11 * 60 + 30:
        return minutes - (9 * 60 + 30)
    if minutes < 13 * 60:
        return 120
    if minutes <= 15 * 60:
        return 121 + minutes - 13 * 60
    return 241


@dataclass
class DayVolumeCurve:
    """单个交易日逐分钟累计成交额曲线（元）。"""

    date: str
    slot_amounts: Dict[int, float] = field(default_factory=dict)
    full_amount: float = 0.0

    def amount_at(self, slot: int) -> float:
        if not self.slot_amounts:
            return 0.0
        if slot in self.slot_amounts:
            return self.slot_amounts[slot]
        best = -1
        for k in self.slot_amounts:
            if k <= slot and k > best:
                best = k
        if best >= 0:
            return self.slot_amounts[best]
        first = min(self.slot_amounts)
        return self.slot_amounts[first]


@dataclass
class MarketVolumeBaseline:
    """沪深两市近两日分时累计成交额基准。"""

    days: List[DayVolumeCurve] = field(default_factory=list)

    def prev_curve_for(self, quote_date: str = "") -> Optional[DayVolumeCurve]:
        if not self.days:
            return None
        if quote_date:
            for d in self.days:
                if d.date and d.date < quote_date:
                    return d
            for d in self.days:
                if d.date != quote_date:
                    return d
        return self.days[1] if len(self.days) >= 2 else self.days[0]

    def today_curve_for(self, quote_date: str = "") -> Optional[DayVolumeCurve]:
        if not self.days or not quote_date:
            return None
        for d in self.days:
            if d.date == quote_date:
                return d
        return None


@dataclass
class MarketVolumeSnapshot:
    """实时两市量能快照：当前成交额、较昨日同期放缩量、全天预估、大小盘风格差与盘中量能拐点。"""

    total_amount: float
    sh_amount: float = 0.0
    sz_amount: float = 0.0
    prev_same_amount: float = 0.0
    prev_full_amount: float = 0.0
    delta_amount: Optional[float] = None
    delta_pct: Optional[float] = None
    est_full_amount: Optional[float] = None
    is_closed: bool = False
    slot: int = 0
    time_label: str = ""
    style_diff: Optional[float] = None
    vol_trend: str = ""
    vol_trend_label: str = ""
    vol_trend_ratio: Optional[float] = None


@dataclass(frozen=True)
class VolumeTrend:
    """个股或指数盘中分钟级量能拐点状态（缩量转放量 / 放量转缩量）。"""

    kind: str = ""
    label: str = ""
    stealth_label: str = ""
    ratio: Optional[float] = None
    price_chg_pct: float = 0.0


def parse_five_day_volume_payload(code: str, payload: dict) -> List[DayVolumeCurve]:
    """解析腾讯 5 日分时接口（/appstock/app/day/query）中的逐分钟累计成交额。"""
    norm = normalize_a_share_code(code)
    node = (payload.get("data") or {}).get(norm)
    if not isinstance(node, dict):
        return []
    raw_days = node.get("data") or []
    curves: List[DayVolumeCurve] = []
    for day in raw_days:
        if not isinstance(day, dict):
            continue
        raw_date = str(day.get("date") or "")
        date_str = (
            f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            if (len(raw_date) == 8 and raw_date.isdigit())
            else raw_date
        )
        slot_map: Dict[int, float] = {}
        max_amt = 0.0
        for row in day.get("data") or []:
            parts = str(row).split()
            if len(parts) < 4:
                continue
            hhmm = parts[0]
            if len(hhmm) == 4 and hhmm.isdigit() and int(hhmm) > 1500:
                continue
            slot = hhmm_to_slot(hhmm)
            amt = max(0.0, _safe_float(parts[3]))
            if slot is None or amt <= 0:
                continue
            slot_map[slot] = amt
            if amt > max_amt:
                max_amt = amt
        if slot_map:
            curves.append(DayVolumeCurve(date=date_str, slot_amounts=slot_map, full_amount=max_amt))
    curves.sort(key=lambda c: c.date, reverse=True)
    return curves


def merge_market_volume_baselines(sh_days: List[DayVolumeCurve], sz_days: List[DayVolumeCurve]) -> MarketVolumeBaseline:
    """按交易日期合并沪市与深市的逐分钟累计成交额曲线。"""
    sz_by_date = {d.date: d for d in sz_days if d.date}
    merged: List[DayVolumeCurve] = []
    for sh in sh_days:
        sz = sz_by_date.get(sh.date)
        if sz is None:
            continue
        all_slots = sorted(set(sh.slot_amounts) | set(sz.slot_amounts))
        combined = {sl: sh.amount_at(sl) + sz.amount_at(sl) for sl in all_slots}
        merged.append(DayVolumeCurve(date=sh.date, slot_amounts=combined, full_amount=sh.full_amount + sz.full_amount))
    merged.sort(key=lambda c: c.date, reverse=True)
    return MarketVolumeBaseline(days=merged[:3])


def _fetch_day_query_with_fallback(code: str, timeout: float = 4.5) -> dict[str, Any]:
    path_main = f"/appstock/app/day/query?code={code}"
    path_bak = f"/ifzqgtimg/appstock/app/day/query?_var=&code={code}"
    try:
        payload = _parse_json_with_prefix(_IFZQ_CLIENT.get_bytes(path_main, timeout=timeout))
        if parse_five_day_volume_payload(code, payload):
            return payload
    except Exception:
        pass
    return _parse_json_with_prefix(_QQ_PROXY_CLIENT.get_bytes(path_bak, timeout=timeout))


def fetch_market_volume_baseline(timeout: float = 4.5) -> Optional[MarketVolumeBaseline]:
    """抓取上证+深证近两日分时累计成交额基准（ifzq 主源 + proxy 备源）。"""
    sh_payload = _fetch_day_query_with_fallback("sh000001", timeout=timeout)
    sz_payload = _fetch_day_query_with_fallback("sz399001", timeout=timeout)
    sh_days = parse_five_day_volume_payload("sh000001", sh_payload)
    sz_days = parse_five_day_volume_payload("sz399001", sz_payload)
    baseline = merge_market_volume_baselines(sh_days, sz_days)
    return baseline if baseline.days else None


def _closest_slot(slots: Iterable[int], target: int, max_gap: int) -> Optional[int]:
    best: Optional[int] = None
    best_key: Optional[Tuple[int, int]] = None
    for s in slots:
        gap = abs(s - target)
        if gap <= max_gap:
            key = (gap, 1 if s > target else 0)
            if best_key is None or key < best_key:
                best_key = key
                best = s
    return best


def compute_market_volume_trend(
    today_slots: Dict[int, float],
    prev_curve: Optional[DayVolumeCurve],
    slot: int,
) -> Tuple[str, str, Optional[float]]:
    """计算两市实时量能拐点（缩量转放量 / 放量转缩量），优先用昨日同窗口成交额归一化。"""
    if slot < 10 or slot >= SLOT_CLOSE or not today_slots:
        return "", "", None

    keys = today_slots.keys()
    k_end = _closest_slot(keys, slot, 1)
    k_mid = _closest_slot(keys, slot - 5, 2)
    k_start = _closest_slot(keys, max(0, slot - 20), 3)
    if k_end is None or k_mid is None or k_start is None:
        return "", "", None
    if not (k_start < k_mid < k_end):
        return "", "", None
    if (k_end - k_mid) < 3 or (k_mid - k_start) < 5:
        return "", "", None

    recent_amt = today_slots[k_end] - today_slots[k_mid]
    prior_amt = today_slots[k_mid] - today_slots[k_start]
    if recent_amt <= 0 or prior_amt <= 0:
        return "", "", None

    if prev_curve is not None:
        prev_recent = prev_curve.amount_at(k_end) - prev_curve.amount_at(k_mid)
        prev_prior = prev_curve.amount_at(k_mid) - prev_curve.amount_at(k_start)
        if prev_recent > 0 and prev_prior > 0:
            recent_rel = recent_amt / prev_recent
            prior_rel = prior_amt / prev_prior
            accel = recent_rel / prior_rel
            if (prior_rel <= 1.05 and recent_rel >= 1.15 and accel >= 1.25) or (
                prior_rel < 0.95 and accel >= 1.35 and (recent_rel - prior_rel) >= 0.20
            ):
                return "expand", "↗缩转放", accel
            if (prior_rel >= 0.95 and recent_rel <= 0.85 and accel <= 0.78) or (
                prior_rel > 1.05 and accel <= 0.72 and (prior_rel - recent_rel) >= 0.22
            ):
                return "shrink", "↘放转缩", accel
            return "", "", accel

    if k_start < 15 or (k_start <= 120 < k_end):
        return "", "", None
    accel = (recent_amt / (k_end - k_mid)) / (prior_amt / (k_mid - k_start))
    if accel >= 1.55:
        return "expand", "↗缩转放", accel
    if accel <= 0.55:
        return "shrink", "↘放转缩", accel
    return "", "", accel


def compute_stock_volume_trend(data: Optional[IntradayData]) -> VolumeTrend:
    """根据个股/ETF 分时逐分钟成交额判断最近 5 分钟相对前 15 分钟的放缩量拐点。"""
    if data is None or not data.points:
        return VolumeTrend()

    items: List[Tuple[int, IntradayPoint]] = []
    for pt in data.points:
        sl = hhmm_to_slot(pt.time_str)
        if sl is not None and 5 <= sl <= 241:
            items.append((sl, pt))
    if len(items) < 15:
        return VolumeTrend()

    use_amount = any(pt.amount > 0 for _sl, pt in items)

    def _val(pt: IntradayPoint) -> float:
        return pt.amount if use_amount else pt.volume

    last_slot = items[-1][0]
    if len(items) >= 16 and last_slot != SLOT_LUNCH and last_slot < SLOT_CLOSE:
        prev5_avg = sum(_val(pt) for _sl, pt in items[-6:-1]) / 5.0
        if prev5_avg > 0 and _val(items[-1][1]) < prev5_avg * 0.60:
            items = items[:-1]
    if len(items) < 15:
        return VolumeTrend()

    win_slots = [sl for sl, _pt in items[-20:]]
    # 跨越午休（11:30 -> 13:00）或存在长时间停顿缺口时不发量能拐点，避免 13:01 误报放量
    if win_slots and win_slots[0] <= SLOT_LUNCH < win_slots[-1]:
        return VolumeTrend()
    if len(win_slots) >= 2 and (win_slots[-1] - win_slots[0]) > 35:
        return VolumeTrend()

    recent_pts = [pt for _sl, pt in items[-5:]]
    prior_pts = [pt for _sl, pt in items[-20:-5]]
    recent_vals = [_val(pt) for pt in recent_pts]
    prior_vals = [_val(pt) for pt in prior_pts]
    recent_avg = sum(recent_vals) / len(recent_vals)
    prior_avg = sum(prior_vals) / len(prior_vals)
    if prior_avg <= 0:
        return VolumeTrend()

    ratio = recent_avg / prior_avg
    p0 = prior_pts[-1].price
    p1 = recent_pts[-1].price
    chg = (p1 / p0 - 1.0) * 100.0 if p0 > 0 else 0.0

    if ratio >= 1.75 and sum(1 for v in recent_vals if v >= prior_avg * 1.25) >= 2:
        if chg >= 0.30:
            return VolumeTrend("expand_up", "↗放量拉", "+V↑", ratio, chg)
        if chg <= -0.30:
            return VolumeTrend("expand_down", "↘放量砸", "+V↓", ratio, chg)
        return VolumeTrend("expand", "↗缩转放", "+V", ratio, chg)

    if ratio <= 0.48 and sum(1 for v in recent_vals if v <= prior_avg * 0.70) >= 3:
        return VolumeTrend("shrink", "↘放转缩", "-V", ratio, chg)

    return VolumeTrend(ratio=ratio, price_chg_pct=chg)


def compute_market_volume_snapshot(
    sh_quote: Optional[Quote],
    sz_quote: Optional[Quote],
    baseline: Optional[MarketVolumeBaseline],
    hs300_quote: Optional[Quote] = None,
    csi1000_quote: Optional[Quote] = None,
    today_slots: Optional[Dict[int, float]] = None,
) -> Optional[MarketVolumeSnapshot]:
    """结合实时沪深指数报价与昨日分时基准，计算两市量能、较昨日同期增减、全天预估与量能拐点。"""
    if sh_quote is None or sz_quote is None:
        return None
    sh_amt = max(0.0, sh_quote.amount)
    sz_amt = max(0.0, sz_quote.amount)
    total = sh_amt + sz_amt
    if total <= 0:
        return None

    ts = sh_quote.updated_at or sz_quote.updated_at or ""
    slot = hhmm_to_slot(ts)
    if slot is None:
        slot = SLOT_CLOSE
    is_closed = slot >= SLOT_CLOSE
    quote_date = sh_quote.date or sz_quote.date

    style_diff: Optional[float] = None
    if (
        hs300_quote is not None
        and csi1000_quote is not None
        and hs300_quote.price > 0
        and csi1000_quote.price > 0
    ):
        style_diff = csi1000_quote.change_pct - hs300_quote.change_pct

    snap = MarketVolumeSnapshot(
        total_amount=total,
        sh_amount=sh_amt,
        sz_amount=sz_amt,
        is_closed=is_closed,
        slot=slot,
        time_label=ts[:5] if len(ts) >= 5 else ts,
        style_diff=style_diff,
    )

    prev_curve = baseline.prev_curve_for(quote_date) if baseline is not None else None
    if prev_curve is not None and prev_curve.full_amount > 0:
        prev_same = prev_curve.full_amount if is_closed else prev_curve.amount_at(slot)
        if prev_same > 0:
            snap.prev_same_amount = prev_same
            snap.prev_full_amount = prev_curve.full_amount
            snap.delta_amount = total - prev_same
            snap.delta_pct = (snap.delta_amount / prev_same) * 100.0
            if not is_closed and slot >= 2:
                snap.est_full_amount = prev_curve.full_amount * (total / prev_same)

    if not is_closed:
        merged_today: Dict[int, float] = {}
        today_curve = baseline.today_curve_for(quote_date) if baseline is not None else None
        if today_curve is not None:
            for sl, amt in today_curve.slot_amounts.items():
                if amt > 0:
                    merged_today[sl] = amt
        if today_slots:
            for sl, amt in today_slots.items():
                if amt > merged_today.get(sl, 0.0):
                    merged_today[sl] = amt
        if total > merged_today.get(slot, 0.0):
            merged_today[slot] = total
        if merged_today:
            vt_kind, vt_label, vt_ratio = compute_market_volume_trend(merged_today, prev_curve, slot)
            snap.vol_trend = vt_kind
            snap.vol_trend_label = vt_label
            snap.vol_trend_ratio = vt_ratio
    return snap


@dataclass
class KBar:
    """一根日 K。"""

    date: str
    open: float
    close: float
    high: float
    low: float
    volume: float = 0.0


def parse_kline_payload(code: str, payload: dict) -> List[KBar]:
    """解析腾讯日 K 接口返回。"""
    norm = normalize_a_share_code(code)
    node = (payload.get("data") or {}).get(norm)
    if not isinstance(node, dict):
        return []
    rows = node.get("qfqday") or node.get("day") or []
    bars: List[KBar] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        o, c, h, l = (_safe_float(str(row[i])) for i in (1, 2, 3, 4))
        if min(o, c, h, l) <= 0:
            continue
        bars.append(
            KBar(
                date=str(row[0]),
                open=o,
                close=c,
                high=h,
                low=l,
                volume=_safe_float(str(row[5])) if len(row) > 5 else 0.0,
            )
        )
    return bars


def _has_price_split_jump(rows: list[list[Any]], threshold: float = 0.22) -> bool:
    """检测日 K 序列中是否存在超出常规涨跌幅限制的份额拆分/合并跳变（如 1拆2 / 1拆3）。"""
    prev_c = 0.0
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 3:
            continue
        o = _safe_float(str(r[1]))
        c = _safe_float(str(r[2]))
        if c <= 0:
            continue
        if prev_c > 0 and (
            (o > 0 and abs(o / prev_c - 1.0) > threshold)
            or abs(c / prev_c - 1.0) > threshold
        ):
            return True
        prev_c = c
    return False


def _merge_etf_qfq_with_raw_precision(
    qfq_rows: list[list[Any]],
    raw_rows: list[list[Any]],
) -> list[list[Any]]:
    """用不复权 3 位小数行回填前复权中最新未除权日被截成 2 位小数的 OHLC，兼顾拆股连续性与 3 位精度。"""
    raw_by_date: dict[str, list[Any]] = {}
    for r in raw_rows or []:
        if isinstance(r, (list, tuple)) and len(r) >= 5:
            raw_by_date[str(r[0]).strip()[:10]] = list(r)
    merged: list[list[Any]] = []
    for r in qfq_rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 5:
            continue
        row = list(r)
        d = str(row[0]).strip()[:10]
        raw_r = raw_by_date.get(d)
        if raw_r is not None:
            qc = _safe_float(str(row[2]))
            rc = _safe_float(str(raw_r[2]))
            # 仅当日期相同且收盘价一致（处于最新一次拆股之后，误差 <= 1.5%）时回填 3 位小数原始价格
            if rc > 0 and qc > 0 and abs(rc - qc) / rc <= 0.015:
                row = list(raw_r)
        merged.append(row)
    return merged


def _fetch_daily_kline_rows_once(
    norm: str,
    n: int,
    fq_mode: str,
    timeout: float,
    open_fn: Any,
) -> list[list[Any]]:
    urls = (
        f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={norm},day,,,{n},{fq_mode}",
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?_var=&param={norm},day,,,{n},{fq_mode}",
    )
    last_exc: Optional[Exception] = None
    any_ok = False
    stub: list[list[Any]] = []
    for url in urls:
        req = urllib_request.Request(
            url,
            headers={
                "User-Agent": _DEFAULT_UA,
                "Referer": "https://gu.qq.com/",
                "Connection": "close",
            },
            method="GET",
        )
        try:
            with open_fn(req, timeout=timeout) as resp:
                data = _parse_json_with_prefix(resp.read())
            any_ok = True
            node = (data.get("data") or {}).get(norm) or {}
            rows = node.get("qfqday") or node.get("day") or []
            if isinstance(rows, list) and len(rows) > 1:
                return rows
            if isinstance(rows, list) and rows:
                stub = stub or rows  # 主源对行业指数有时只给当天一根，历史要到备源拿
        except Exception as exc:
            last_exc = exc
    if not any_ok and last_exc is not None:
        raise last_exc
    return stub


def fetch_daily_kline_rows(
    code: str,
    count: int = 80,
    timeout: float = 6.0,
    fq: Optional[str] = None,
    opener: Any = None,
) -> list[list[Any]]:
    """拉取腾讯日 K 原始行列表（ifzq.gtimg.cn 主源 + proxy.finance.qq.com 备源）。

    fq=None 时：
    - 指数走不复权；普通股票走 qfq；
    - ETF 先拉不复权保留 3 位小数精度，若窗口内检测到拆股/合并跳变（>22%），
      自动切前复权 qfq 并用不复权回填最新未除权区间 3 位小数，彻底避免 MA144/斐波那契失真。
    """
    norm = normalize_code_loose(code)
    if not norm:
        return []
    n = max(15, min(240, int(count)))
    open_fn = opener or urllib_request.urlopen
    if fq is None:
        fq_mode = "" if (is_etf_or_fund(norm) or norm in INDEX_LABEL_MAP) else "qfq"
    else:
        fq_mode = str(fq).strip().lower()

    rows = _fetch_daily_kline_rows_once(norm, n, fq_mode, timeout, open_fn)
    if fq is None and is_etf_or_fund(norm) and _has_price_split_jump(rows):
        try:
            qfq_rows = _fetch_daily_kline_rows_once(norm, n, "qfq", timeout, open_fn)
            if qfq_rows:
                return _merge_etf_qfq_with_raw_precision(qfq_rows, rows)
        except Exception:
            pass
    return rows


def fetch_kline_daily(code: str, count: int = 60, timeout: float = 4.0) -> List[KBar]:
    """抓最近 count 个交易日的日 KBar 列表（ifzq 主源 + proxy 备源，自动兼容 ETF 拆股前复权）。"""
    norm = normalize_a_share_code(code)
    rows = fetch_daily_kline_rows(norm, count=count, timeout=timeout, fq=None)
    return parse_kline_payload(norm, {"data": {norm: {"day": rows}}})


def compute_moving_averages(
    bars: List[KBar],
    periods: Tuple[int, ...] = (5, 13, 20),
    live_price: float = 0.0,
    live_date: str = "",
) -> Dict[int, Optional[float]]:
    """根据日 K 收盘价与当日实时价计算各周期均线（如 MA5 / MA13 / MA20）。"""
    closes = [b.close for b in bars if b.close > 0]
    if bars and live_price > 0:
        last_date = bars[-1].date
        if live_date and last_date == live_date:
            closes[-1] = live_price
        elif live_date and last_date < live_date:
            closes.append(live_price)
        elif not live_date:
            closes[-1] = live_price
    out: Dict[int, Optional[float]] = {}
    for n in periods:
        if n > 0 and len(closes) >= n:
            out[n] = sum(closes[-n:]) / float(n)
        else:
            out[n] = None
    return out


BOX_DAYS, RANGE_DAYS = 5, 13  # 箱体、波段高低点各往回看几个交易日


def compute_daily_technicals_from_rows(
    rows: list[list[Any]],
    live_price: Optional[float] = None,
    today_str: str = "",
    *,
    live_high: float = 0.0,
    live_low: float = 0.0,
    day_done: bool = False,
) -> dict[str, Any]:
    """计算日线 MA5/10/13/20/34/60/144、BOLL(20,2)、前日高低收、5 日箱体与 13 日波段高低点。

    5 日、13 日高低点只看走完的日子：把没走完的今天算进去，低点会跟着价格一路往下挪，永远跌不破。
    收盘以后传 ``day_done=True``，今天才算走完的一天。
    """
    parsed: list[tuple[str, float, float, float, float, float]] = []
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 3:
            continue
        try:
            d = str(r[0]).strip()
            o = float(r[1]) if len(r) > 1 else float(r[2])
            c = float(r[2])
            h = float(r[3]) if len(r) > 3 else max(o, c)
            lo = float(r[4]) if len(r) > 4 else min(o, c)
            v = max(0.0, float(r[5])) if len(r) > 5 else 0.0
            parsed.append((d, o, c, h, lo, v))
        except (TypeError, ValueError):
            continue

    closes: list[tuple[str, float]] = [(d, c) for d, _o, c, _h, _lo, _v in parsed]
    today_open = False  # 最后一根是还没走完的今天

    if live_price is not None and live_price > 0:
        d_str = today_str.strip()
        if not d_str:
            now_bj = datetime.now(BEIJING_TZ)
            # 周末或盘前未开盘时不把昨日收盘价重复追加成新交易日
            if now_bj.weekday() < 5 and (now_bj.hour, now_bj.minute) >= (9, 25):
                d_str = now_bj.strftime("%Y-%m-%d")
        if d_str:
            lp = float(live_price)
            top, bottom = max(lp, live_high), min(lp, live_low) if live_low > 0 else lp
            if closes and closes[-1][0] == d_str:
                closes[-1] = (d_str, lp)
                d0, o0, _c0, h0, lo0, v0 = parsed[-1]
                parsed[-1] = (d0, o0, lp, max(h0, top), min(lo0, bottom) if lo0 > 0 else bottom, v0)
            elif not closes or d_str > closes[-1][0]:
                closes.append((d_str, lp))
                parsed.append((d_str, lp, lp, top, bottom, 0.0))
            today_open = not day_done and parsed[-1][0] == d_str

    vals = [c for _, c in closes if c > 0]
    out: dict[str, Any] = {
        "count": len(vals),
        "ma5": None,
        "ma10": None,
        "ma13": None,
        "ma20": None,
        "ma34": None,
        "ma60": None,
        "ma144": None,
        "boll_upper": None,
        "boll_mid": None,
        "boll_lower": None,
        "boll_pos_pct": None,
        "prev_high": None,
        "prev_low": None,
        "prev_close": None,
        "low_5d": None,
        "high_5d": None,
        "low_5d_date": "",
        "low_13d": None,
        "high_13d": None,
        "range_to": "",
        "vol_ratio_20d": None,
    }
    if not vals:
        return out

    def _ma(n: int) -> Optional[float]:
        return round(sum(vals[-n:]) / n, 4) if len(vals) >= n else None

    for n in (5, 10, 13, 20, 34, 60, 144):
        out[f"ma{n}"] = _ma(n)

    if len(vals) >= 20:
        win = vals[-20:]
        mid = sum(win) / 20.0
        var = sum((x - mid) ** 2 for x in win) / 20.0
        std = math.sqrt(var)
        upper = mid + 2.0 * std
        lower = mid - 2.0 * std
        out["boll_mid"] = round(mid, 4)
        out["boll_upper"] = round(upper, 4)
        out["boll_lower"] = round(lower, 4)
        cur = vals[-1]
        if upper > lower:
            out["boll_pos_pct"] = round((cur - lower) / (upper - lower) * 100.0, 1)

    # 前一交易日高低收（用于跳空缺口与支撑/压力参考）
    if len(parsed) >= 2:
        prev_bar = parsed[-2]
        if prev_bar[3] > 0:
            out["prev_high"] = round(prev_bar[3], 4)
        if prev_bar[4] > 0:
            out["prev_low"] = round(prev_bar[4], 4)
        if prev_bar[2] > 0:
            out["prev_close"] = round(prev_bar[2], 4)

    # 近 5 个、13 个走完的交易日的最高、最低
    done = [b for b in (parsed[:-1] if today_open else parsed) if b[4] > 0]
    if done:
        out["range_to"] = done[-1][0]
        for n in (BOX_DAYS, RANGE_DAYS):
            out[f"low_{n}d"] = round(min(b[4] for b in done[-n:]), 4)
            out[f"high_{n}d"] = round(max(b[3] for b in done[-n:]), 4)
        out["low_5d_date"] = min(done[-BOX_DAYS:][::-1], key=lambda b: b[4])[0]  # 一样低的，取离得最近的那天

    vols_pos = [b[5] for b in parsed if b[5] > 0]
    if len(vols_pos) >= 21:
        avg20_v = sum(vols_pos[-21:-1]) / 20.0
        if avg20_v > 0:
            out["vol_ratio_20d"] = round(vols_pos[-1] / avg20_v, 2)
    return out


@dataclass
class MinBar:
    """一根分钟 K 线（如 m15 / m60）。"""

    time_str: str
    open: float
    close: float
    high: float
    low: float
    volume: float = 0.0


@dataclass(frozen=True)
class Ma55Snapshot:
    """15m / 60m MA20·MA55·MA233 均线结构与量能共振快照（兰斯洛t 多周期通解 + 量价共振）。"""

    period: str
    ma55: float
    prev_ma55: float
    prev_close: float
    cur_price: float
    cur_low: float
    vol_ratio: Optional[float] = None
    dist_pct: float = 0.0
    signal: str = ""
    signal_label: str = ""
    ma20: Optional[float] = None
    prev_ma20: Optional[float] = None
    ma233: Optional[float] = None
    prev_ma233: Optional[float] = None
    ma20_signal: str = ""
    ma20_signal_label: str = ""
    ma233_above_close: Optional[bool] = None
    dist_ma233_pct: Optional[float] = None
    ma55_slope: Optional[float] = None
    ma233_slope: Optional[float] = None


def parse_mkline_payload(code: str, period: str, payload: dict) -> List[MinBar]:
    """解析腾讯分钟 K 线接口返回。"""
    norm = normalize_a_share_code(code)
    node = (payload.get("data") or {}).get(norm)
    if not isinstance(node, dict):
        return []
    rows = node.get(period) or []
    bars: List[MinBar] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        o, c, h, l = (_safe_float(str(row[i])) for i in (1, 2, 3, 4))
        if min(o, c, h, l) <= 0:
            continue
        vol = max(0.0, _safe_float(str(row[5]))) if len(row) > 5 else 0.0
        bars.append(MinBar(time_str=str(row[0]).strip(), open=o, close=c, high=h, low=l, volume=vol))
    return bars


def fetch_minute_kline_rows(
    code: str,
    period: str = "m15",
    count: int = 80,
    timeout: float = 6.0,
    opener: Any = None,
) -> list[list[Any]]:
    """拉取腾讯分钟 K 线原始行（m15 / m60），主源 ifzq.gtimg.cn + 备源 proxy.finance.qq.com。"""
    norm = normalize_code_loose(code)
    if not norm:
        return []
    p = str(period).strip().lower() or "m15"
    n = max(56, min(240, int(count)))
    urls = (
        f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={norm},{p},,{n}",
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?_var=&param={norm},{p},,{n}",
    )

    def _has_rows(obj: dict[str, Any]) -> bool:
        node = (obj.get("data") or {}).get(norm) or {}
        rows = node.get(p) or []
        return isinstance(rows, list) and len(rows) > 0

    data = _fetch_json_with_fallback(urls, timeout=timeout, opener=opener, validator=_has_rows)
    node = (data.get("data") or {}).get(norm) or {}
    rows = node.get(p) or []
    return rows if isinstance(rows, list) else []


def fetch_kline_minutes(code: str, period: str = "m15", count: int = 80, timeout: float = 4.0) -> List[MinBar]:
    """抓最近 count 根分钟 MinBar 列表（ifzq 主源失败或空数据时直接降级到 proxy.finance.qq.com）。"""
    norm = normalize_a_share_code(code)
    p = str(period).strip().lower() or "m15"
    n = max(56, min(240, int(count)))
    try:
        raw_bytes = _IFZQ_CLIENT.get_bytes(f"/appstock/app/kline/mkline?param={norm},{p},,{n}", timeout=timeout)
        bars = parse_mkline_payload(norm, p, _parse_json_with_prefix(raw_bytes))
        if bars:
            return bars
    except Exception:
        pass
    raw_bytes = _QQ_PROXY_CLIENT.get_bytes(f"/ifzqgtimg/appstock/app/kline/mkline?_var=&param={norm},{p},,{n}", timeout=timeout)
    return parse_mkline_payload(norm, p, _parse_json_with_prefix(raw_bytes))


def _parse_mkline_dt(ts: str) -> Optional[datetime]:
    s = (ts or "").strip()
    if len(s) != 12 or not s.isdigit():
        return None
    try:
        return datetime(int(s[:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]), int(s[10:12]), tzinfo=BEIJING_TZ)
    except ValueError:
        return None


def compute_ma55_snapshot(
    bars: List[MinBar],
    period: str = "m15",
    live_price: float = 0.0,
    now_bj: Optional[datetime] = None,
    vol_trend_kind: str = "",
) -> Optional[Ma55Snapshot]:
    """计算指定分钟周期的标准 MA55，并结合时间归一化成交量评估 4 类量价共振信号。"""
    valid = [b for b in bars if b.close > 0]
    if len(valid) < 56:
        return None

    closes = [b.close for b in valid]
    vols = [max(0.0, b.volume) for b in valid]
    cur_low = valid[-1].low
    end_dt = _parse_mkline_dt(valid[-1].time_str)
    cur_dt = _to_beijing_dt(now_bj) if now_bj is not None else None
    if live_price > 0:
        lp = float(live_price)
        # 若最后一根 K 线已收盘且当前时间明显晚于该根（如缓存未刷新或次日开盘首根未出），不篡改已收盘旧 K 线
        if end_dt is not None and cur_dt is not None and cur_dt > end_dt + timedelta(seconds=30):
            closes.append(lp)
            cur_low = lp
        else:
            closes[-1] = lp
            cur_low = min(cur_low, lp) if cur_low > 0 else lp

    cur_price = closes[-1]
    prev_close = closes[-2]
    ma55 = sum(closes[-55:]) / 55.0
    prev_ma55 = sum(closes[-56:-1]) / 55.0
    if ma55 <= 0 or prev_ma55 <= 0:
        return None

    period_min = 60 if period == "m60" else (30 if period == "m30" else (5 if period == "m5" else 15))
    vol_ratio: Optional[float] = None
    avg5 = (sum(vols[-6:-1]) / 5.0) if len(vols) >= 6 else 0.0
    if avg5 > 0:
        if end_dt is not None and cur_dt is not None and end_dt.date() == cur_dt.date():
            bar_start = end_dt - timedelta(minutes=period_min)
            if bar_start <= cur_dt < end_dt:
                elapsed_in_bar = (cur_dt - bar_start).total_seconds() / 60.0
                if elapsed_in_bar < 3.0:
                    if vols[-1] >= avg5 * 0.80:
                        vol_ratio = (vols[-1] * (period_min / max(1.0, elapsed_in_bar))) / avg5
                    elif len(vols) >= 7:
                        prev_avg5 = sum(vols[-7:-2]) / 5.0
                        if prev_avg5 > 0:
                            vol_ratio = vols[-2] / prev_avg5
                    else:
                        vol_ratio = vols[-1] / avg5
                else:
                    projected = vols[-1] * (period_min / elapsed_in_bar)
                    vol_ratio = projected / avg5
            else:
                vol_ratio = vols[-1] / avg5
        else:
            vol_ratio = vols[-1] / avg5

    ptag = f"{period_min}m"
    is_vol_up = (vol_ratio is not None and vol_ratio >= 1.30) or vol_trend_kind in ("expand", "expand_up")
    is_vol_down_break = (vol_ratio is not None and vol_ratio >= 1.30) or vol_trend_kind in ("expand", "expand_down")
    is_vol_shrink = (vol_ratio is not None and vol_ratio <= 0.78) or vol_trend_kind == "shrink"
    is_vol_weak = (vol_ratio is not None and vol_ratio <= 0.95) or vol_trend_kind == "shrink"

    signal = ""
    signal_label = ""
    if prev_close >= prev_ma55 * 0.999 and cur_price < ma55 * 0.997 and is_vol_down_break:
        signal = "break_down"
        signal_label = f"放量跌破{ptag}55"
    elif prev_close <= prev_ma55 * 1.001 and cur_price > ma55 * 1.001 and is_vol_up:
        signal = "breakout_up"
        signal_label = f"放量突破{ptag}55"
    elif prev_close > prev_ma55 * 1.002 and (ma55 * 0.997 <= cur_price <= ma55 * 1.003) and cur_low <= ma55 * 1.004 and is_vol_shrink:
        signal = "pullback_hold"
        signal_label = f"缩量回踩{ptag}55"
    elif prev_close < prev_ma55 * 0.999 and (ma55 * 0.995 <= cur_price <= ma55 * 1.001) and is_vol_weak:
        signal = "resist_stall"
        signal_label = f"冲{ptag}55滞涨"

    # 补充兰斯洛t 体系的 MA20（试探加仓/首段减仓）与 MA233（上方做T参考位）
    ma20 = sum(closes[-20:]) / 20.0
    prev_ma20 = sum(closes[-21:-1]) / 20.0
    cur_open = valid[-1].open if (len(closes) == len(valid)) else cur_price
    is_red_bar = cur_price >= cur_open
    near_ma20 = abs(cur_price - ma20) / ma20 <= 0.004 if ma20 > 0 else False
    # 检测近 4 根内是否先击穿 MA20 后首根红 K 收回
    had_recent_break_ma20 = False
    if len(closes) >= 25:
        for k in range(2, 6):
            past_c = closes[-k]
            past_m20 = sum(closes[-k - 19 : -k + 1]) / 20.0
            if past_c < past_m20 * 0.999:
                had_recent_break_ma20 = True
                break
    ma20_signal = ""
    ma20_signal_label = ""
    if prev_close >= prev_ma20 * 0.999 and cur_price < ma20 * 0.997:
        ma20_signal = "break_down_ma20"
        ma20_signal_label = f"跌破{ptag}20"
    elif is_red_bar and cur_price >= ma20 * 0.998 and (near_ma20 or cur_low <= ma20 * 1.004):
        if had_recent_break_ma20:
            ma20_signal = "break_reclaim_ma20"
            ma20_signal_label = f"击穿收回{ptag}20"
        else:
            ma20_signal = "hold_at_ma20"
            ma20_signal_label = f"回踩承接{ptag}20"

    ma233: Optional[float] = None
    prev_ma233: Optional[float] = None
    ma233_above_close: Optional[bool] = None
    dist_ma233_pct: Optional[float] = None
    ma233_slope: Optional[float] = None
    if len(closes) >= 233:
        ma233 = sum(closes[-233:]) / 233.0
        ma233_above_close = ma233 > cur_price
        if cur_price > 0:
            dist_ma233_pct = (ma233 / cur_price - 1.0) * 100.0
        if len(closes) >= 234:
            prev_ma233 = sum(closes[-234:-1]) / 233.0
            ma233_slope = ma233 - prev_ma233

    return Ma55Snapshot(
        period=period,
        ma55=ma55,
        prev_ma55=prev_ma55,
        prev_close=prev_close,
        cur_price=cur_price,
        cur_low=cur_low,
        vol_ratio=vol_ratio,
        dist_pct=(cur_price / ma55 - 1.0) * 100.0,
        signal=signal,
        signal_label=signal_label,
        ma20=ma20,
        prev_ma20=prev_ma20,
        ma233=ma233,
        prev_ma233=prev_ma233,
        ma20_signal=ma20_signal,
        ma20_signal_label=ma20_signal_label,
        ma233_above_close=ma233_above_close,
        dist_ma233_pct=dist_ma233_pct,
        ma55_slope=ma55 - prev_ma55,
        ma233_slope=ma233_slope,
    )


@dataclass
class SearchHit:
    """按名称 / 拼音 / 代码搜到的一只证券。"""

    code: str
    name: str
    pinyin: str = ""
    kind: str = ""


_SEARCH_KINDS = {"GP-A": "", "GP-A-KCB": "科创板", "ETF": "ETF", "LOF": "LOF", "FJ": "REIT", "KZZ": "可转债", "ZQ": "可转债"}
_HINT_RE = re.compile(r'v_hint="([^"]*)"')


def _unescape(text: str) -> str:
    try:
        return text.encode("latin-1", "backslashreplace").decode("unicode_escape")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return text


def parse_search_payload(text: str, limit: int = 12) -> List[SearchHit]:
    m = _HINT_RE.search(text or "")
    if not m or m.group(1) in ("", "N"):
        return []
    hits: List[SearchHit] = []
    seen = set()
    for item in m.group(1).split("^"):
        f = item.split("~")
        if len(f) < 5 or f[0] not in ("sh", "sz", "bj") or not re.fullmatch(r"\d{6}", f[1]):
            continue
        kind = _SEARCH_KINDS.get(f[4])
        if kind is None:
            continue
        code = f"{f[0]}{f[1]}"
        if code in seen:
            continue
        seen.add(code)
        hits.append(SearchHit(code=code, name=_unescape(f[2]).strip(), pinyin=f[3].lower(), kind=kind))
        if len(hits) >= limit:
            break
    return hits


def search_securities(keyword: str, timeout: float = 3.0, limit: int = 12) -> List[SearchHit]:
    """按汉字名称、拼音首字母或部分代码搜索沪深北股票和场内基金。"""
    kw = (keyword or "").strip()
    if not kw:
        return []
    from urllib.parse import quote as _q

    raw = _SEARCH_CLIENT.get_bytes(f"/s3/?v=2&t=all&c=1&q={_q(kw)}", timeout=timeout)
    return parse_search_payload(raw.decode("utf-8", errors="replace"), limit=limit)


def fetch_quotes(codes: Iterable[str], timeout: float = 3.5) -> Tuple[Dict[str, Quote], Optional[str]]:
    """拉取多只证券实时行情，优先腾讯财经，失败或缺失时自动回退新浪财经。"""
    unique_codes: List[str] = []
    seen = set()
    for c in codes:
        try:
            norm = normalize_a_share_code(c)
        except ValueError:
            continue
        if norm not in seen:
            seen.add(norm)
            unique_codes.append(norm)

    if not unique_codes:
        return {}, None

    quotes: Dict[str, Quote] = {}
    errors: List[str] = []

    try:
        quotes = fetch_quotes_tencent(unique_codes, timeout=timeout)
    except Exception as exc:
        errors.append(f"腾讯接口异常: {exc}")

    now_mono = time.monotonic()
    with _MISSING_QUOTE_LOCK:
        # 若腾讯本次成功拿到报价则清除负缓存
        for c in quotes:
            _MISSING_QUOTE_UNTIL.pop(c, None)
        missing = [c for c in unique_codes if c not in quotes and _MISSING_QUOTE_UNTIL.get(c, 0.0) <= now_mono]
    if missing:
        try:
            fallback = fetch_quotes_sina(missing, timeout=timeout)
            quotes.update(fallback)
            # 仅在腾讯和新浪均正常响应且都查无此代码时记入短周期负缓存
            if not errors:
                still_missing = [c for c in missing if c not in fallback]
                if still_missing:
                    with _MISSING_QUOTE_LOCK:
                        for c in still_missing:
                            _MISSING_QUOTE_UNTIL[c] = now_mono + _MISSING_QUOTE_TTL_SEC
                        if len(_MISSING_QUOTE_UNTIL) > 500:
                            expired = [k for k, v in _MISSING_QUOTE_UNTIL.items() if v <= now_mono]
                            for k in expired:
                                _MISSING_QUOTE_UNTIL.pop(k, None)
        except Exception as exc:
            errors.append(f"新浪接口异常: {exc}")

    if not quotes and errors:
        return {}, "；".join(errors)

    return quotes, None
