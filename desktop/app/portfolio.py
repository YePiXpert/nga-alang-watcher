"""持仓配置持久化与实时盈亏计算引擎。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app import paths
from app.quote_service import (
    BEIJING_TZ,
    DEFAULT_INDICES,
    INDEX_LABEL_MAP,
    Quote,
    is_etf_or_fund,
    normalize_a_share_code,
)


def get_today_str(now: Optional[datetime] = None) -> str:
    """获取当前北京时间日期字符串 YYYY-MM-DD。"""
    dt = now.astimezone(BEIJING_TZ) if now else datetime.now(BEIJING_TZ)
    return dt.strftime("%Y-%m-%d")


@dataclass
class Holding:
    """单只持仓记录。"""

    code: str  # 规范化代码，如 sh600519
    cost: float  # 持仓成本价（允许为负数，兼容做T降本）
    shares: float  # 持仓股数（通常为整数，兼容零股/基金份额）
    alias: str = ""  # 可选自定义名称/简称
    buy_date: str = ""  # 若等于今天(YYYY-MM-DD)，当日盈亏按成本价计算，次日自动按昨收计算
    trade_date: str = ""  # 当日发生交易流水日期 YYYY-MM-DD
    today_buy_shares: float = 0.0
    today_buy_amount: float = 0.0
    today_sell_shares: float = 0.0
    today_sell_amount: float = 0.0


@dataclass
class PriceAlert:
    """个股或大盘指数盘中价格/涨跌幅预警规则。"""

    code: str  # 规范化代码，如 sh600036 或 sh000001
    enabled: bool = True
    high_price: Optional[float] = None  # 涨破提醒价（现价 >= high_price）
    low_price: Optional[float] = None  # 跌破提醒价（现价 <= low_price）
    pct_limit: Optional[float] = None  # 涨跌幅异动阈值（abs(change_pct) >= pct_limit）


@dataclass
class FeeRates:
    """个人专属券商费率模板（已预设真实费率，支持配置自定义）。"""

    stock_commission_rate: float = 0.0000854  # 股票佣金万0.854
    stock_min_commission: float = 0.5  # 起步 0.5 元
    stock_transfer_rate: float = 0.00001  # 过户费万0.1（双向）
    stock_stamp_tax_rate: float = 0.0005  # 印花税万5（仅卖出）
    etf_commission_rate: float = 0.0001  # ETF/LOF 佣金万1
    etf_min_commission: float = 0.2  # 起步 0.2 元
    sh_bond_commission_rate: float = 0.000044  # 沪市可转债万0.44
    sz_bond_commission_rate: float = 0.00008  # 深市可转债万0.8
    bond_min_commission: float = 0.5  # 可转债均起步 0.5 元


ORB_STYLES = ("liquid", "ring", "glass")  # 水位球 / 光环球 / 玻璃球
SORT_MODES = ("default", "daily", "pct", "value")  # 建仓顺序 / 今日盈亏 / 涨跌幅 / 市值


@dataclass
class AppSettings:
    """悬浮窗外观与行为偏好。"""

    refresh_seconds: float = 1.0
    opacity: float = 1.0
    theme: str = "dark"  # "dark"(暗夜) / "light"(浅色) / "stealth"(素色隐蔽)
    orb_style: str = "ring"
    orb_size: int = 46  # 球的直径：46 小号 / 60 大号
    orb_quiet: bool = True  # 低调配色：只有数字带颜色，球体不铺色块
    orb_idle_fade: bool = True  # 鼠标不在球上时半透明，靠近才变实
    panel_mode: str = "quiet"  # 点开球后：quiet 精简清单（上班摸鱼用）/ full 完整面板
    quiet_curve: bool = False  # 精简清单顶部展开今日收益曲线（点“今日”切换）
    hide_from_capture: bool = True  # 截图、录屏、共享屏幕时不出现（自己屏幕上照常显示）
    move_alert: bool = True  # 持仓和自选急涨急跌、碰到涨跌停时提醒
    sort_mode: str = "default"
    hover_expand: bool = False  # 鼠标移到球上自动弹出面板
    click_outside_collapse: bool = True  # 点面板外面自动收起
    show_indices: bool = True
    show_market_volume: bool = True  # 显示沪深两市实时成交额、较昨日同期放缩量与全天预估
    indices: List[str] = field(default_factory=lambda: list(DEFAULT_INDICES))
    privacy_mode: bool = False  # 金额显示为 ****，只看百分比
    auto_hide_closed: bool = False  # 休市时自动隐藏到托盘
    alert_disguise_title: str = "日程提醒"
    alert_sound: bool = False
    fee_rates: FeeRates = field(default_factory=FeeRates)
    boss_key: str = "Alt+Q"
    always_on_top: bool = True
    lock_position: bool = False
    edge_hide: bool = True  # 拖到屏幕左/右/上边缘后半隐，鼠标碰到再滑出
    dock_edge: str = ""  # 当前贴靠的边："left" / "right" / "top" / ""
    window_x: Optional[int] = None  # 球的位置
    window_y: Optional[int] = None
    auto_start: bool = False
    # 云端大脑（VPS）统一协同配置
    cloud_enabled: bool = True
    cloud_url: str = ""
    cloud_token: str = ""
    cloud_poll_seconds: int = 15
    cloud_last_event_id: int = 0
    cloud_state_revision: int = 0
    cloud_primary_symbol: str = "sh588170"
    cloud_box_low: Optional[float] = None
    cloud_box_high: Optional[float] = None
    cloud_stop_loss: Optional[float] = None
    cloud_toast_categories: List[str] = field(
        default_factory=lambda: ["sentinel", "volume", "alang", "screener", "nightly"]
    )
    cloud_show_alang_bar: bool = True
    local_alerts_when_cloud_online: bool = False
    # 旧版（v3 及以前）字段，只在迁移到账本时读取
    today_closed_pnl: float = 0.0
    today_closed_pnl_date: str = ""


@dataclass
class AppConfig:
    """应用配置。v4 起持仓由账本（ledger.json）重放得到，这里的 holdings 只在迁移旧数据时使用。"""

    holdings: List[Holding] = field(default_factory=list)
    alerts: List[PriceAlert] = field(default_factory=list)
    settings: AppSettings = field(default_factory=AppSettings)
    watchlist: List[str] = field(default_factory=list)  # 自选股（规范代码）
    aliases: Dict[str, str] = field(default_factory=dict)  # 自定义简称
    schema: int = 4


@dataclass
class PositionMetrics:
    """单只持仓实时计算结果。"""

    holding: Holding
    quote: Optional[Quote]
    display_name: str
    stealth_name: str
    price: float
    prev_close: float
    change_pct: float
    market_value: float
    cost_value: float
    daily_pnl: float
    total_pnl: float
    total_pnl_pct: Optional[float]  # 负成本或零成本时为 None
    precision: int
    has_quote: bool
    is_bought_today: bool = False
    daily_mode_label: str = "老仓(按昨收)"


@dataclass
class PortfolioSummary:
    """全部持仓汇总结果。"""

    positions: List[PositionMetrics]
    total_market_value: float
    total_cost_value: float
    total_daily_pnl: float
    total_daily_pnl_pct: float
    total_pnl: float
    total_pnl_pct: Optional[float]
    quoted_count: int
    total_count: int
    closed_daily_pnl: float = 0.0


def get_config_path() -> Path:
    """配置文件路径（便携优先，见 app.paths）。"""
    return paths.config_path()


def load_config(path: Optional[Path] = None) -> AppConfig:
    """从 JSON 文件加载持仓与设置，文件不存在或损坏时返回默认配置。"""
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return AppConfig()

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppConfig()
    if not isinstance(raw, dict):
        return AppConfig()

    holdings: List[Holding] = []
    for item in raw.get("holdings", []):
        try:
            code = normalize_a_share_code(str(item.get("code", "")))
            cost = float(item.get("cost", 0.0))
            shares = float(item.get("shares", 0.0))
            alias = str(item.get("alias", "")).strip()
            buy_date = str(item.get("buy_date", "")).strip()
            trade_date = str(item.get("trade_date", "")).strip()
            today_buy_shares = max(0.0, float(item.get("today_buy_shares", 0.0)))
            today_buy_amount = float(item.get("today_buy_amount", 0.0))
            today_sell_shares = max(0.0, float(item.get("today_sell_shares", 0.0)))
            today_sell_amount = float(item.get("today_sell_amount", 0.0))
            if shares > 0:
                holdings.append(
                    Holding(
                        code=code,
                        cost=cost,
                        shares=shares,
                        alias=alias,
                        buy_date=buy_date,
                        trade_date=trade_date,
                        today_buy_shares=today_buy_shares,
                        today_buy_amount=today_buy_amount,
                        today_sell_shares=today_sell_shares,
                        today_sell_amount=today_sell_amount,
                    )
                )
        except (ValueError, TypeError):
            continue

    alerts: List[PriceAlert] = []
    for item in raw.get("alerts", []):
        if not isinstance(item, dict):
            continue
        try:
            code = normalize_a_share_code(str(item.get("code", "")))
            hp = float(item["high_price"]) if item.get("high_price") not in (None, "") else None
            lp = float(item["low_price"]) if item.get("low_price") not in (None, "") else None
            pl = float(item["pct_limit"]) if item.get("pct_limit") not in (None, "") else None
            if hp is None and lp is None and pl is None:
                continue
            alerts.append(
                PriceAlert(
                    code=code,
                    enabled=bool(item.get("enabled", True)),
                    high_price=hp,
                    low_price=lp,
                    pct_limit=abs(pl) if pl is not None and pl > 0 else None,
                )
            )
        except (ValueError, TypeError):
            continue

    s_raw = raw.get("settings", {}) if isinstance(raw.get("settings"), dict) else {}
    legacy_stealth = bool(s_raw.get("stealth_mode", False))
    theme = str(s_raw.get("theme", "stealth" if legacy_stealth else "dark")).strip().lower()
    if theme not in ("dark", "light", "stealth"):
        theme = "dark"

    orb_style = str(s_raw.get("orb_style", "ring")).strip().lower()
    if orb_style not in ORB_STYLES:
        orb_style = "ring"
    if "orb_size" not in s_raw and s_raw:
        orb_style = "ring"  # 2026-11-27 用户嫌球扎眼，选了“小号低调光环 + 平时半透明”；老配置第一次升级时换过去
    try:
        orb_size = 60 if int(s_raw.get("orb_size", 46)) >= 53 else 46
    except (TypeError, ValueError):
        orb_size = 46
    panel_mode = str(s_raw.get("panel_mode", "quiet")).strip().lower()
    if panel_mode not in ("quiet", "full"):
        panel_mode = "quiet"
    sort_mode = str(s_raw.get("sort_mode", "default")).strip().lower()
    if sort_mode not in SORT_MODES:
        sort_mode = "default"
    schema = int(raw.get("schema", 3)) if str(raw.get("schema", 3)).isdigit() else 3
    opacity = max(0.3, min(1.0, float(s_raw.get("opacity", 1.0))))
    if schema < 4 and opacity in (0.94, 0.96):  # 旧版默认的半透明，新版带投影后发灰，改回不透明
        opacity = 1.0

    raw_indices = s_raw.get("indices")
    indices: List[str] = []
    if isinstance(raw_indices, list):
        for c in raw_indices:
            try:
                norm = normalize_a_share_code(str(c))
                if norm in INDEX_LABEL_MAP and norm not in indices:
                    indices.append(norm)
            except ValueError:
                continue
    if not indices:
        indices = list(DEFAULT_INDICES)

    try:
        raw_refresh = float(s_raw.get("refresh_seconds", 1.0))
    except (TypeError, ValueError):
        raw_refresh = 1.0
    refresh_seconds = round(max(0.5, min(60.0, raw_refresh)), 1)

    fr_raw = s_raw.get("fee_rates") if isinstance(s_raw.get("fee_rates"), dict) else {}
    def _fr(key: str, default: float) -> float:
        try:
            val = float(fr_raw.get(key, default))
            return val if val >= 0 else default
        except (TypeError, ValueError):
            return default

    fee_rates = FeeRates(
        stock_commission_rate=_fr("stock_commission_rate", 0.0000854),
        stock_min_commission=_fr("stock_min_commission", 0.5),
        stock_transfer_rate=_fr("stock_transfer_rate", 0.00001),
        stock_stamp_tax_rate=_fr("stock_stamp_tax_rate", 0.0005),
        etf_commission_rate=_fr("etf_commission_rate", 0.0001),
        etf_min_commission=_fr("etf_min_commission", 0.2),
        sh_bond_commission_rate=_fr("sh_bond_commission_rate", 0.000044),
        sz_bond_commission_rate=_fr("sz_bond_commission_rate", 0.00008),
        bond_min_commission=_fr("bond_min_commission", 0.5),
    )

    def _opt_cfg_float(key: str) -> Optional[float]:
        val = s_raw.get(key)
        if val is None or val == "":
            return None
        try:
            fv = float(val)
            return round(fv, 4) if fv >= 0 else None
        except (TypeError, ValueError):
            return None

    if "cloud_toast_categories" in s_raw and isinstance(s_raw.get("cloud_toast_categories"), list):
        toast_cats = [str(x).strip().lower() for x in s_raw["cloud_toast_categories"] if str(x).strip()]
    else:
        toast_cats = ["sentinel", "volume", "alang", "screener", "nightly"]

    dock = s_raw.get("dock_edge")
    settings = AppSettings(
        refresh_seconds=refresh_seconds,
        opacity=opacity,
        theme=theme,
        orb_style=orb_style,
        orb_size=orb_size,
        orb_quiet=bool(s_raw.get("orb_quiet", True)),
        orb_idle_fade=bool(s_raw.get("orb_idle_fade", True)),
        panel_mode=panel_mode,
        quiet_curve=bool(s_raw.get("quiet_curve", False)),
        hide_from_capture=bool(s_raw.get("hide_from_capture", True)),
        move_alert=bool(s_raw.get("move_alert", True)),
        sort_mode=sort_mode,
        hover_expand=bool(s_raw.get("hover_expand", False)),
        click_outside_collapse=bool(s_raw.get("click_outside_collapse", True)),
        show_indices=bool(s_raw.get("show_indices", True)),
        show_market_volume=bool(s_raw.get("show_market_volume", True)),
        indices=indices,
        privacy_mode=bool(s_raw.get("privacy_mode", False)),
        auto_hide_closed=bool(s_raw.get("auto_hide_closed", False)),
        alert_disguise_title=str(s_raw.get("alert_disguise_title", "日程提醒")).strip(),
        alert_sound=bool(s_raw.get("alert_sound", False)),
        fee_rates=fee_rates,
        boss_key=str(s_raw.get("boss_key", "Alt+Q")).strip() or "Alt+Q",
        always_on_top=bool(s_raw.get("always_on_top", True)),
        lock_position=bool(s_raw.get("lock_position", False)),
        edge_hide=bool(s_raw.get("edge_hide", True)),
        dock_edge=str(dock) if dock in ("left", "right", "top") else "",
        window_x=int(s_raw["window_x"]) if isinstance(s_raw.get("window_x"), (int, float)) else None,
        window_y=int(s_raw["window_y"]) if isinstance(s_raw.get("window_y"), (int, float)) else None,
        auto_start=bool(s_raw.get("auto_start", False)),
        cloud_enabled=bool(s_raw.get("cloud_enabled", True)),
        cloud_url=str(s_raw.get("cloud_url", "")).strip(),
        cloud_token=str(s_raw.get("cloud_token", "")).strip(),
        cloud_poll_seconds=max(5, min(120, int(s_raw.get("cloud_poll_seconds", 15) or 15))),
        cloud_last_event_id=max(0, int(s_raw.get("cloud_last_event_id", 0) or 0)),
        cloud_state_revision=max(0, int(s_raw.get("cloud_state_revision", 0) or 0)),
        cloud_primary_symbol=str(s_raw.get("cloud_primary_symbol", "sh588170")).strip().lower() or "sh588170",
        cloud_box_low=_opt_cfg_float("cloud_box_low"),
        cloud_box_high=_opt_cfg_float("cloud_box_high"),
        cloud_stop_loss=_opt_cfg_float("cloud_stop_loss"),
        cloud_toast_categories=toast_cats,
        cloud_show_alang_bar=bool(s_raw.get("cloud_show_alang_bar", True)),
        local_alerts_when_cloud_online=bool(s_raw.get("local_alerts_when_cloud_online", False)),
        today_closed_pnl=float(s_raw.get("today_closed_pnl", 0.0) or 0.0),
        today_closed_pnl_date=str(s_raw.get("today_closed_pnl_date", "")).strip(),
    )

    watchlist: List[str] = []
    for c in raw.get("watchlist", []) if isinstance(raw.get("watchlist"), list) else []:
        try:
            norm = normalize_a_share_code(str(c))
        except ValueError:
            continue
        if norm not in watchlist:
            watchlist.append(norm)
    aliases: Dict[str, str] = {}
    if isinstance(raw.get("aliases"), dict):
        for c, name in raw["aliases"].items():
            try:
                norm = normalize_a_share_code(str(c))
            except ValueError:
                continue
            if str(name).strip():
                aliases[norm] = str(name).strip()
    for h in holdings:  # 旧版把简称存在持仓上
        if h.alias and h.code not in aliases:
            aliases[h.code] = h.alias
    return AppConfig(holdings=holdings, alerts=alerts, settings=settings, watchlist=watchlist, aliases=aliases, schema=schema)


def save_config(config: AppConfig, path: Optional[Path] = None) -> Path:
    """保存持仓、预警与设置到本地 JSON 文件。"""
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": config.schema,
        "alerts": [asdict(a) for a in config.alerts],
        "settings": asdict(config.settings),
        "watchlist": list(config.watchlist),
        "aliases": dict(config.aliases),
    }
    if config.holdings:  # 只有迁移前的旧数据或导入的旧备份才会带持仓
        payload["holdings"] = [asdict(h) for h in config.holdings]
    paths.write_text_atomic(cfg_path, json.dumps(payload, ensure_ascii=False, indent=2), mode=0o600)
    return cfg_path


def _stealth_label(code: str) -> str:
    """生成低压低调模式下的隐蔽标识，如 sh600519 -> #519。"""
    digits = code[2:] if len(code) >= 8 else code
    return f"#{digits[-4:]}" if len(digits) >= 4 else f"#{digits}"


def calculate_portfolio(
    holdings: List[Holding],
    quotes: Dict[str, Quote],
    today: Optional[str] = None,
    closed_pnl: float = 0.0,
    closed_pnl_date: str = "",
) -> PortfolioSummary:
    """根据持仓与实时行情计算各股与组合汇总盈亏。

    当日盈亏口径（全场景自动适配）：
    - 当日存在加/减仓/做T流水（`trade_date == 当天`）：
      `现价 × 当前股数 - 昨收价 × 期初股数 - 当日买入额 + 当日卖出额`
    - 仅勾选「今日新买」且无额外流水（`buy_date == 当天`）：`(现价 - 成本价) × 股数`
    - 纯老仓或已跨天：`(现价 - 昨收价) × 股数`
    """
    today_str = today or get_today_str()
    positions: List[PositionMetrics] = []
    total_market_value = 0.0
    total_cost_value = 0.0
    total_daily_pnl = 0.0
    total_daily_base_value = 0.0
    total_pnl = 0.0
    quoted_count = 0

    for h in holdings:
        q = quotes.get(h.code)
        cost_val = h.cost * h.shares
        stealth_name = _stealth_label(h.code)
        has_today_trades = (h.trade_date == today_str) and (h.today_buy_shares > 0 or h.today_sell_shares > 0)
        bought_today = bool(h.buy_date and h.buy_date == today_str)

        if has_today_trades:
            mode_label = "今日调仓/做T"
            is_bought_flag = True
        elif bought_today:
            mode_label = "今日新买(按成本)"
            is_bought_flag = True
        else:
            mode_label = "老仓(按昨收)"
            is_bought_flag = False

        if q is not None and q.price > 0:
            quoted_count += 1
            price = q.price
            prev_close = q.prev_close if q.prev_close > 0 else price
            market_val = price * h.shares
            pos_total_pnl = (price - h.cost) * h.shares

            if has_today_trades:
                prev_shares = max(0.0, h.shares - h.today_buy_shares + h.today_sell_shares)
                daily_pnl = price * h.shares - prev_close * prev_shares - h.today_buy_amount + h.today_sell_amount
                daily_base_val = prev_close * prev_shares + h.today_buy_amount
                if daily_base_val <= 0:
                    daily_base_val = prev_close * h.shares
            elif bought_today:
                daily_pnl = pos_total_pnl
                daily_base_val = cost_val if cost_val > 0 else prev_close * h.shares
            else:
                daily_pnl = (price - prev_close) * h.shares
                daily_base_val = prev_close * h.shares

            if cost_val > 0:
                pos_total_pnl_pct: Optional[float] = (pos_total_pnl / cost_val) * 100.0
            else:
                pos_total_pnl_pct = None

            display_name = h.alias or q.name or h.code[2:]
            positions.append(
                PositionMetrics(
                    holding=h,
                    quote=q,
                    display_name=display_name,
                    stealth_name=stealth_name,
                    price=price,
                    prev_close=prev_close,
                    change_pct=q.change_pct,
                    market_value=market_val,
                    cost_value=cost_val,
                    daily_pnl=daily_pnl,
                    total_pnl=pos_total_pnl,
                    total_pnl_pct=pos_total_pnl_pct,
                    precision=q.precision,
                    has_quote=True,
                    is_bought_today=is_bought_flag,
                    daily_mode_label=mode_label,
                )
            )
            total_market_value += market_val
            total_cost_value += cost_val
            total_daily_pnl += daily_pnl
            total_daily_base_value += daily_base_val
            total_pnl += pos_total_pnl
        else:
            display_name = h.alias or h.code[2:]
            positions.append(
                PositionMetrics(
                    holding=h,
                    quote=None,
                    display_name=display_name,
                    stealth_name=stealth_name,
                    price=0.0,
                    prev_close=0.0,
                    change_pct=0.0,
                    market_value=0.0,
                    cost_value=cost_val,
                    daily_pnl=0.0,
                    total_pnl=0.0,
                    total_pnl_pct=None,
                    precision=2,
                    has_quote=False,
                    is_bought_today=is_bought_flag,
                    daily_mode_label=mode_label,
                )
            )

    active_closed_pnl = closed_pnl if (closed_pnl_date == today_str and closed_pnl != 0) else 0.0
    if active_closed_pnl != 0:
        total_daily_pnl += active_closed_pnl

    total_daily_pnl_pct = (total_daily_pnl / total_daily_base_value * 100.0) if total_daily_base_value > 0 else 0.0
    total_pnl_pct: Optional[float] = (total_pnl / total_cost_value * 100.0) if total_cost_value > 0 else None

    return PortfolioSummary(
        positions=positions,
        total_market_value=total_market_value,
        total_cost_value=total_cost_value,
        total_daily_pnl=total_daily_pnl,
        total_daily_pnl_pct=total_daily_pnl_pct,
        total_pnl=total_pnl,
        total_pnl_pct=total_pnl_pct,
        quoted_count=quoted_count,
        total_count=len(holdings),
        closed_daily_pnl=active_closed_pnl,
    )


def detect_security_type(code: str) -> str:
    """识别 A 股证券品种：'stock' | 'etf' | 'sh_bond' | 'sz_bond'。"""
    norm = normalize_a_share_code(code).lower()
    if norm.startswith(("sh110", "sh111", "sh113", "sh118")):
        return "sh_bond"
    if norm.startswith(("sz123", "sz127", "sz128")):
        return "sz_bond"
    if is_etf_or_fund(norm):
        return "etf"
    return "stock"


def estimate_trade_fee(
    code: str,
    side: str,
    price: float,
    shares: float,
    fee_rates: Optional[FeeRates] = None,
) -> Tuple[float, str]:
    """根据证券类型与买卖方向自动计算预估交易总费用与明细文案。"""
    if price <= 0 or shares <= 0:
        return 0.0, ""

    norm = normalize_a_share_code(code)
    rates = fee_rates or FeeRates()
    sec_type = detect_security_type(norm)
    amount = price * shares

    if sec_type == "etf":
        comm = round(max(rates.etf_min_commission, amount * rates.etf_commission_rate), 2)
        return comm, f"ETF/LOF 佣金 {comm:.2f}元"

    if sec_type == "sh_bond":
        comm = round(max(rates.bond_min_commission, amount * rates.sh_bond_commission_rate), 2)
        return comm, f"沪债 佣金 {comm:.2f}元"

    if sec_type == "sz_bond":
        comm = round(max(rates.bond_min_commission, amount * rates.sz_bond_commission_rate), 2)
        return comm, f"深债 佣金 {comm:.2f}元"

    # 股票：佣金（最低0.5元）+ 过户费万0.1（双向）+ 印花税万5（仅卖出）
    comm = round(max(rates.stock_min_commission, amount * rates.stock_commission_rate), 2)
    transfer = round(amount * rates.stock_transfer_rate, 2)
    is_sell = side.strip().lower() == "sell"
    stamp = round(amount * rates.stock_stamp_tax_rate, 2) if is_sell else 0.0
    total = round(comm + transfer + stamp, 2)
    if is_sell:
        return total, f"佣金 {comm:.2f} + 过户 {transfer:.2f} + 印花税 {stamp:.2f} = {total:.2f}元"
    return total, f"佣金 {comm:.2f} + 过户 {transfer:.2f} = {total:.2f}元"


def calibrate_fee_rates(
    rates: FeeRates, code: str, side: str, price: float, shares: float, actual_fee: float
) -> Optional[Tuple[FeeRates, str]]:
    """用一笔交割单上的实际费用反推费率。返回 (新费率, 说明)；推不出来或没变化返回 None。"""
    amount = price * shares
    if amount <= 0 or actual_fee <= 0:
        return None
    sec = detect_security_type(code)
    is_sell = side.strip().lower() == "sell"
    if sec == "stock":
        other = round(amount * rates.stock_transfer_rate, 2) + (round(amount * rates.stock_stamp_tax_rate, 2) if is_sell else 0.0)
        rate_attr, min_attr, label = "stock_commission_rate", "stock_min_commission", "股票"
    elif sec == "etf":
        other, rate_attr, min_attr, label = 0.0, "etf_commission_rate", "etf_min_commission", "ETF"
    elif sec == "sh_bond":
        other, rate_attr, min_attr, label = 0.0, "sh_bond_commission_rate", "bond_min_commission", "沪市可转债"
    else:
        other, rate_attr, min_attr, label = 0.0, "sz_bond_commission_rate", "bond_min_commission", "深市可转债"
    comm = round(actual_fee - other, 2)
    if comm <= 0:
        return None
    cur_rate, cur_min = getattr(rates, rate_attr), getattr(rates, min_attr)
    if abs(comm - round(max(cur_min, amount * cur_rate), 2)) < 0.005:
        return None  # 现有费率已经算得出这个数
    implied = comm / amount
    looks_round = abs(comm * 10 - round(comm * 10)) < 1e-6  # 0.1 的整数倍，像是“最低 X 元”
    new = FeeRates(**asdict(rates))
    if looks_round and implied > cur_rate * 1.5:
        setattr(new, min_attr, comm)
        return new, f"{label}最低佣金 {cur_min:g} 元 → {comm:g} 元"
    new_rate = round(implied, 7)
    setattr(new, rate_attr, new_rate)
    if comm < cur_min:
        setattr(new, min_attr, comm)
    return new, f"{label}佣金 万{cur_rate * 10000:.3f} → 万{new_rate * 10000:.3f}"


def format_signed_money(value: float, compact: bool = False) -> str:
    """格式化带正负号的金额。"""
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    abs_val = abs(value)
    if compact:
        if abs_val >= 10000:
            return f"{sign}{abs_val / 10000:.2f}万"
        if abs_val >= 1000:
            return f"{sign}{abs_val:,.1f}"
        return f"{sign}{abs_val:,.2f}"
    if abs_val >= 10000:
        return f"{sign}{abs_val:,.1f}"
    return f"{sign}{abs_val:,.2f}"


def format_signed_pct(value: Optional[float]) -> str:
    """格式化带正负号的百分比。"""
    if value is None:
        return "回本"
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}{abs(value):.2f}%"


def format_orb_money(value: float) -> str:
    """为悬浮球球心格式化超短盈亏数字（保证不溢出圆球）。"""
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    abs_val = abs(value)
    if abs_val >= 100000:
        return f"{sign}{abs_val / 10000:.0f}w"
    if abs_val >= 10000:
        return f"{sign}{abs_val / 10000:.1f}w"
    if abs_val >= 1000:
        return f"{sign}{abs_val / 1000:.1f}k"
    if abs_val >= 100:
        return f"{sign}{abs_val:.0f}"
    if abs_val >= 10:
        return f"{sign}{abs_val:.0f}"
    return f"{sign}{abs_val:.1f}"


def format_orb_index(price: float) -> str:
    """为悬浮球球心格式化大盘指数点位（保证在 60px 圆球中不溢出）。"""
    if price <= 0:
        return "--"
    if price >= 10000:
        return f"{price:.0f}"
    if price >= 1000:
        return f"{price:.0f}"
    return f"{price:.1f}"


