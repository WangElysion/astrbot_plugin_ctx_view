"""「看上下文」的统计层：把 provider_stats 全表聚合成日 / 模型 / 渠道 / 小时维度。

ctx_core 负责「某个会话现在多大」，这里负责「这些天一共花了多少、花在哪」。
纯标准库，不 import astrbot；插件、网页视图和命令行共用。

口径：
  - created_at 存的是 UTC，统一换成东八区再按「本地日」分桶；
  - 每条请求的花费 = 未命中 × miss 单价 + 命中 × hit 单价 + 输出 × out 单价；
  - 缓存省下的钱 = 把命中的 token 按未命中价重算后的差额；
  - 谷时折扣（可选，默认关）按请求发生时刻判断，不按当前时刻。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

try:  # 插件以包的方式加载
    from . import ctx_core
except ImportError:  # pragma: no cover - 命令行/兜底
    import ctx_core  # type: ignore[no-redef]

_KIND_LABEL = {
    "FriendMessage": "私聊",
    "GroupMessage": "群聊",
    "GuildMessage": "频道",
}

_OK_STATUS = {"completed", "success", "ok", ""}
_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


# ---------------------------------------------------------------- 价格


@dataclass
class PriceBook:
    """默认单价 + 按模型覆盖。单价单位是「元 / token」。"""

    default: ctx_core.Prices = field(default_factory=ctx_core.Prices)
    overrides: dict[str, ctx_core.Prices] = field(default_factory=dict)

    def for_model(self, model: str) -> ctx_core.Prices:
        key = (model or "").strip().lower()
        if not key:
            return self.default
        if key in self.overrides:
            return self.overrides[key]
        leaf = key.split("/")[-1]
        return self.overrides.get(leaf, self.default)


def parse_price_book(default: ctx_core.Prices, raw: object) -> PriceBook:
    """把配置里的 JSON 文本解析成按模型的价格表。

    形如 {"deepseek-reasoner": {"miss": 4, "hit": 0.04, "out": 16}}，
    数字单位是「元 / 百万 token」，与配置项一致。
    """
    book = PriceBook(default=default)
    if not raw:
        return book
    text = str(raw).strip()
    if not text:
        return book
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return book
    if not isinstance(data, dict):
        return book
    for model, value in data.items():
        if not isinstance(value, dict):
            continue
        try:
            miss = float(value.get("miss", default.miss * 1_000_000))
            hit = float(value.get("hit", default.hit * 1_000_000))
            out = float(value.get("out", default.out * 1_000_000))
        except (TypeError, ValueError):
            continue
        book.overrides[str(model).strip().lower()] = ctx_core.Prices(
            miss=miss / 1_000_000,
            hit=hit / 1_000_000,
            out=out / 1_000_000,
        )
    return book


# ---------------------------------------------------------------- 峰谷


@dataclass(frozen=True)
class OffPeak:
    """DeepSeek 官方 API 的峰谷计价。

    官方口径：北京时间周一至周五（不含法定节假日）的 09:00–12:00、14:00–18:00
    是峰时，按原价；其余所有时间（含两个午休间隙、夜间、周末和节假日全天）是谷时，
    按 discount 打折（默认五折）。配置里的默认单价就是峰时价。

    holidays 里的日期整天按谷时算；workdays 里的日期（调休上班）按工作日算，
    用来覆盖落在周末的补班日。峰时窗口只支持同一天内的区间（start < end）。
    """

    enabled: bool = False
    windows: tuple[tuple[str, str], ...] = (("09:00", "12:00"), ("14:00", "18:00"))
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5)  # 周一 1 … 周日 7
    holidays: tuple[str, ...] = ()
    workdays: tuple[str, ...] = ()
    discount: float = 0.5

    def ranges(self) -> list[tuple[int, int]]:
        result = []
        for start_text, end_text in self.windows:
            start = _minutes(start_text, allow_24=False)
            end = _minutes(end_text, allow_24=True)
            if start is None or end is None or start >= end:
                continue
            result.append((start, end))
        if not result:
            return []
        result.sort()
        merged: list[tuple[int, int]] = [result[0]]
        for start, end in result[1:]:
            prev_s, prev_e = merged[-1]
            if start <= prev_e:
                merged[-1] = (prev_s, max(prev_e, end))
            else:
                merged.append((start, end))
        return merged

    def is_workday(self, day) -> bool:
        key = day.isoformat()
        if key in self.workdays:
            return True
        if key in self.holidays:
            return False
        return day.isoweekday() in self.weekdays

    def is_peak(self, at: datetime | None) -> bool:
        """峰时 = 工作日 + 落在任一峰时窗口内。"""
        if at is None or not self.is_workday(at.date()):
            return False
        minute = at.hour * 60 + at.minute
        return any(start <= minute < end for start, end in self.ranges())

    def peak_hours(self) -> list[bool]:
        """工作日 24 个小时（0..23）各是否落在峰时窗口内，供前端时段图着色。"""
        intervals = self.ranges()
        return [
            any(start < (hour + 1) * 60 and end > hour * 60 for start, end in intervals)
            for hour in range(24)
        ]

    def factor(self, at: datetime | None) -> float:
        if not self.enabled or at is None:
            return 1.0
        if self.is_peak(at):
            return 1.0
        return max(0.0, min(1.0, float(self.discount)))

    def next_change(self, at: datetime) -> int | None:
        """离下一次峰↔谷切换还有几分钟（按区间边界快速跳转，最多往后找 31 天）。"""
        intervals = self.ranges()
        if not intervals:
            return None
        base = at.replace(second=0, microsecond=0)
        current = self.is_peak(base)
        today = base.date()
        cur_min = base.hour * 60 + base.minute

        for day_offset in range(0, 32):
            day = today + timedelta(days=day_offset)
            if not self.is_workday(day):
                # 非工作日全天谷时；若当前是峰时，跨入这一天 00:00 即切谷时
                if current:
                    delta = day_offset * 1440 - cur_min
                    if delta > 0:
                        return delta
                continue

            for start, end in intervals:
                if current:
                    # 当前处于峰时，找当前（或相邻合并后）峰时窗口的结束点
                    if day_offset == 0 and start <= cur_min < end:
                        # 若结束点刚好是 24:00 且明天也是工作日且从 00:00 开始峰时，则继续顺延
                        if end == 1440:
                            next_day = day + timedelta(days=1)
                            if self.is_workday(next_day) and intervals[0][0] == 0:
                                cur_min = 0
                                break
                        return end - cur_min
                    if day_offset > 0 and start == 0:
                        if end == 1440:
                            next_day = day + timedelta(days=1)
                            if self.is_workday(next_day) and intervals[0][0] == 0:
                                break
                        return day_offset * 1440 + end - cur_min
                else:
                    # 当前处于谷时，找下一个峰时窗口的开始点
                    if day_offset == 0 and start <= cur_min:
                        continue
                    return day_offset * 1440 + start - cur_min
        return None

    def describe(self) -> str:
        windows = "、".join(f"{start}–{end}" for start, end in self.windows)
        return f"工作日 {windows}"


def _minutes(text: str, *, allow_24: bool = False) -> int | None:
    try:
        hour, minute = str(text).strip().split(":")
        hour, minute = int(hour), int(minute)
    except (TypeError, ValueError):
        return None
    if allow_24 and hour == 24 and minute == 0:
        return 1440
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


_DEFAULT_WINDOWS: tuple[tuple[str, str], ...] = (("09:00", "12:00"), ("14:00", "18:00"))
_DEFAULT_WEEKDAYS: tuple[int, ...] = (1, 2, 3, 4, 5)
_WEEKDAY_NAMES = {
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
    "sun": 7,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "日": 7,
    "天": 7,
}


def _parse_windows(raw: object) -> tuple[tuple[str, str], ...]:
    """把配置里的峰时窗口解析成 ((start, end), ...)。

    接受 JSON 二维数组 [["09:00","12:00"], ["14:00","18:00"]]，
    也接受 "09:00-12:00, 14:00-18:00" 这种简写；解析失败回退默认窗口。
    """
    text = str(raw or "").strip()
    if not text:
        return _DEFAULT_WINDOWS
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = text.replace("，", ",").split(",")
    items = data if isinstance(data, list) else []
    windows = []
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item
        else:
            pieces = str(item).replace("–", "-").replace("—", "-").split("-")
            if len(pieces) != 2:
                continue
            start, end = pieces
        start, end = str(start).strip(), str(end).strip()
        start_min = _minutes(start, allow_24=False)
        end_min = _minutes(end, allow_24=True)
        if start_min is None or end_min is None or start_min >= end_min:
            continue
        windows.append((start, end))
    return tuple(windows) or _DEFAULT_WINDOWS


def _weekday_number(text: str) -> int | None:
    text = text.strip().lower()
    if text.isdigit() and 1 <= int(text) <= 7:
        return int(text)
    return _WEEKDAY_NAMES.get(text)


def _parse_weekdays(raw: object) -> tuple[int, ...]:
    """接受 "1-5" / "1,2,3" / "mon-fri"，1=周一 … 7=周日。"""
    text = str(raw or "").strip().lower()
    if not text:
        return _DEFAULT_WEEKDAYS
    values: list[int] = []
    for part in text.replace("，", ",").replace("、", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            first, last = _weekday_number(left), _weekday_number(right)
            if first and last and first <= last:
                values.extend(range(first, last + 1))
            continue
        number = _weekday_number(part)
        if number:
            values.append(number)
    return tuple(sorted(set(values))) or _DEFAULT_WEEKDAYS


def _parse_dates(raw: object) -> tuple[str, ...]:
    """逗号分隔的 YYYY-MM-DD 日期列表，非法项忽略。"""
    text = str(raw or "").strip()
    if not text:
        return ()
    dates = []
    for part in text.replace("，", ",").replace("、", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            dates.append(datetime.strptime(part, "%Y-%m-%d").date().isoformat())
        except ValueError:
            continue
    return tuple(sorted(set(dates)))


def build_offpeak(
    enabled: bool = False,
    windows: object = "",
    weekdays: object = "",
    holidays: object = "",
    workdays: object = "",
    discount: float = 0.5,
) -> OffPeak:
    """从插件配置的原始文本构造 OffPeak，解析失败一律回退默认口径。"""
    return OffPeak(
        enabled=bool(enabled),
        windows=_parse_windows(windows),
        weekdays=_parse_weekdays(weekdays),
        holidays=_parse_dates(holidays),
        workdays=_parse_dates(workdays),
        discount=float(discount),
    )


_BASIS_LABEL = {"official": "官方 API 口径", "list": "原价口径"}


def basis_label(basis: str) -> str:
    return _BASIS_LABEL.get(str(basis or "").strip().lower(), _BASIS_LABEL["official"])


def normalize_basis(value: object) -> str:
    text = str(value or "").strip().lower()
    return "list" if text in {"list", "price", "full", "orig", "原价"} else "official"


def _fmt_until(remain: int | None) -> str:
    if remain is None:
        return "—"
    if remain >= 1440:
        days = remain // 1440
        hours = (remain % 1440) // 60
        return f"{days}天{hours}h" if hours else f"{days}天"
    if remain >= 60:
        return f"{remain // 60}h{remain % 60:02d}m"
    return f"{remain}m"


def peak_state(now: datetime, off: OffPeak, *, applied: bool | None = None) -> dict:
    """当前处在峰时还是谷时，以及还有多久切换。"""
    is_applied = off.enabled if applied is None else bool(applied)
    if not off.enabled:
        return {
            "enabled": False,
            "applied": False,
            "hours": off.peak_hours(),
        }
    active = off.is_peak(now)
    remain = off.next_change(now)
    return {
        "enabled": True,
        "applied": is_applied,
        "active": active,
        "label": "峰时" if active else "谷时",
        "until": _fmt_until(remain),
        "until_minutes": remain,
        "discount": float(off.discount),
        "windows": "、".join(f"{start}–{end}" for start, end in off.windows),
        "schedule": off.describe(),
        "hours": off.peak_hours(),
    }


# ---------------------------------------------------------------- 数据结构


@dataclass
class Request:
    at: datetime | None  # 本地时间
    miss: int
    hit: int
    out: int
    model: str
    umo: str
    status: str
    seconds: float
    cid: str = ""
    plugin_id: str = ""

    @property
    def ctx(self) -> int:
        return self.miss + self.hit

    @property
    def ok(self) -> bool:
        return (self.status or "").strip().lower() in _OK_STATUS


def _source_label(plugin_id: str) -> str:
    pid = (plugin_id or "").strip()
    if not pid:
        return "主对话"
    leaf = pid.split("/")[-1]
    if leaf.startswith("astrbot_plugin_"):
        leaf = leaf[len("astrbot_plugin_") :]
    return leaf or pid


def _kind_of(umo: str) -> str:
    bits = (umo or "").split(":")
    raw = bits[1] if len(bits) > 1 else ""
    return _KIND_LABEL.get(raw, raw or "其他")


def _seconds(start: object, end: object) -> float:
    try:
        value = float(end) - float(start)
    except (TypeError, ValueError):
        return 0.0
    return value if 0 < value < 3600 else 0.0


def _seconds_duration(value: object) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return value if 0 < value < 3600 else 0.0


def load_requests(con: sqlite3.Connection) -> list[Request]:
    store_local = ctx_core._store_is_local(con)
    parts = []
    if ctx_core._has_ledger(con):
        # 4.30.2 起原生请求和插件调用都写 chat_request_stats（duration 直接是秒）
        parts.append(
            "SELECT created_at, token_input_other, token_input_cached, token_output,"
            "       provider_model, umo, status, duration, conversation_id,"
            "       COALESCE(plugin_id, '') AS plugin_id"
            "  FROM chat_request_stats"
        )
    if ctx_core._has_provider_stats(con):
        # 4.30.2 之前历史行保存在 provider_stats
        parts.append(
            "SELECT created_at, token_input_other, token_input_cached, token_output,"
            "       provider_model, umo, status, end_time - start_time, conversation_id,"
            "       '' AS plugin_id"
            "  FROM provider_stats WHERE agent_type = 'internal'"
        )
    if not parts:
        return []
    if len(parts) == 1:
        sql = f"{parts[0]} ORDER BY created_at"
    else:
        sql = f"SELECT * FROM ({' UNION ALL '.join(parts)}) ORDER BY created_at"
    rows = con.execute(sql).fetchall()
    return [
        Request(
            at=ctx_core._local(ctx_core._parse_dt(row[0]), store_local),
            miss=int(row[1] or 0),
            hit=int(row[2] or 0),
            out=int(row[3] or 0),
            model=str(row[4] or ""),
            umo=str(row[5] or ""),
            status=str(row[6] or ""),
            seconds=_seconds_duration(row[7]),
            cid=str(row[8] or ""),
            plugin_id=str(row[9] or ""),
        )
        for row in rows
    ]


# ---------------------------------------------------------------- 聚合


def _blank() -> dict:
    return {
        "requests": 0,
        "miss": 0,
        "hit": 0,
        "out": 0,
        "ctx": 0,
        "cost": 0.0,
        "gross": 0.0,
        "nocache": 0.0,
        "saved": 0.0,
        "fail": 0,
        "seconds": 0.0,
        "lat_n": 0,
    }


def _add(bucket: dict, req: Request, book: PriceBook, off: OffPeak) -> None:
    price = book.for_model(req.model)
    factor = off.factor(req.at)
    raw = req.miss * price.miss + req.hit * price.hit + req.out * price.out
    cost = raw * factor
    nocache = (req.ctx * price.miss + req.out * price.out) * factor
    bucket["requests"] += 1
    bucket["miss"] += req.miss
    bucket["hit"] += req.hit
    bucket["out"] += req.out
    bucket["ctx"] += req.ctx
    bucket["cost"] += cost
    bucket["gross"] += raw
    bucket["nocache"] += nocache
    bucket["saved"] += nocache - cost
    bucket["seconds"] += req.seconds
    if req.seconds > 0:
        bucket["lat_n"] += 1
    if not req.ok:
        bucket["fail"] += 1


def _finish(bucket: dict) -> dict:
    ctx = bucket["ctx"]
    return {
        "requests": bucket["requests"],
        "miss": bucket["miss"],
        "hit": bucket["hit"],
        "out": bucket["out"],
        "ctx": ctx,
        "cost": round(bucket["cost"], 6),
        "gross": round(bucket["gross"], 6),
        "peak_saved": round(bucket["gross"] - bucket["cost"], 6),
        "nocache": round(bucket["nocache"], 6),
        "saved": round(bucket["saved"], 6),
        "rate": round(bucket["hit"] / ctx * 100, 1) if ctx else 0.0,
        "fail": bucket["fail"],
        "avg_seconds": round(bucket["seconds"] / bucket["lat_n"], 2) if bucket["lat_n"] else 0.0,
        "lat_n": bucket["lat_n"],
    }


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


def _label_day(day: datetime, now: datetime) -> str:
    if day.date() == now.date():
        return "今天"
    return f"{day.month}-{day.day}"


def _parse_day(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _day_series_range(
    by_day: dict[str, dict],
    start: date,
    end: date,
) -> list[dict]:
    series = []
    span = max(1, (end - start).days + 1)
    for offset in range(span):
        day = start + timedelta(days=offset)
        key = day.isoformat()
        raw = by_day.get(key)
        item = _finish(raw) if raw else _finish(_blank())
        series.append(
            {
                "day": key,
                "label": f"{day.month}-{day.day}",
                "weekday": _WEEKDAYS[day.weekday()],
                **item,
            }
        )
    return series


def _day_series(
    by_day: dict[str, dict],
    days: int,
    now: datetime,
    prices_note: bool = False,
) -> list[dict]:
    end = now.date()
    start = end - timedelta(days=max(1, days) - 1)
    return _day_series_range(by_day, start, end)


def _range_label(start: date, end: date, today: date, is_custom: bool) -> str:
    if start == end:
        if start == today:
            return f"今天 ({start.isoformat()})"
        if start == today - timedelta(days=1):
            return f"昨天 ({start.isoformat()})"
        return f"{start.isoformat()} (周{_WEEKDAYS[start.weekday()]})"
    span = (end - start).days + 1
    if not is_custom and end == today:
        return f"近 {span} 天"
    return f"{start.isoformat()} 至 {end.isoformat()}（{span} 天）"


def compute(
    db_path,
    *,
    days: int = 14,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    prices: ctx_core.Prices | None = None,
    book: PriceBook | None = None,
    off: OffPeak | None = None,
    basis: str = "official",
    daily_budget: float = 0.0,
    monthly_budget: float = 0.0,
    now: datetime | None = None,
    limit_failures: int = 12,
) -> dict:
    """一次读全表，返回网页/聊天都能用的统计 dict。

    支持按 days（最近 N 天）或显式 start_date / end_date（精确日期区间，含单天）聚合统计窗口；
    顶部概览（today / week / month / all）始终以 now 为基准，不受查询窗口影响。
    """
    prices = prices or ctx_core.Prices()
    book = book or PriceBook(default=prices)
    configured_off = off or OffPeak()
    basis = normalize_basis(basis)
    # 原价口径：不套谷时折扣，当上限估算用；但保留 configured_off 供展示当前时段状态
    effective_off = OffPeak(enabled=False) if basis == "list" else configured_off
    now = now or datetime.now()
    today_date = now.date()

    con = ctx_core.connect(db_path)
    try:
        requests = load_requests(con)
    finally:
        con.close()

    all_b = _blank()
    today_b = _blank()
    week_b = _blank()
    month_b = _blank()
    window_b = _blank()
    by_day: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_kind: dict[str, dict] = {}
    by_plugin: dict[str, dict] = {}
    by_hour: list[dict] = [_blank() for _ in range(24)]
    by_session: dict[str, dict] = {}
    failures: list[tuple[datetime | None, dict]] = []
    latencies: list[float] = []
    first_date = None

    # 自然周：周一 00:00 至今（中国/ISO 习惯，Monday=0 ... Sunday=6）
    week_start = today_date - timedelta(days=today_date.weekday())
    month_start = today_date.replace(day=1)

    parsed_start = _parse_day(start_date)
    parsed_end = _parse_day(end_date)
    is_custom_range = parsed_start is not None or parsed_end is not None
    if is_custom_range:
        window_start = parsed_start or parsed_end or today_date
        window_end = parsed_end or parsed_start or today_date
        if window_start > window_end:
            window_start, window_end = window_end, window_start
        # 安全跨度上限 366 天，避免异常参数生成过多空桶
        if (window_end - window_start).days > 365:
            window_start = window_end - timedelta(days=365)
        days_window = (window_end - window_start).days + 1
    else:
        days_window = max(1, int(days))
        window_end = today_date
        window_start = today_date - timedelta(days=days_window - 1)

    for req in requests:
        _add(all_b, req, book, effective_off)
        req_date = req.at.date() if req.at else None
        if req_date:
            if first_date is None or req_date < first_date:
                first_date = req_date
            key = req_date.isoformat()
            bucket = by_day.setdefault(key, _blank())
            _add(bucket, req, book, effective_off)
        if req_date and req_date == today_date:
            _add(today_b, req, book, effective_off)
        if req_date and week_start <= req_date <= today_date:
            _add(week_b, req, book, effective_off)
        if req_date and month_start <= req_date <= today_date:
            _add(month_b, req, book, effective_off)

        in_window = bool(req_date and window_start <= req_date <= window_end)
        if in_window:
            _add(window_b, req, book, effective_off)
            model = req.model or "未记录"
            _add(by_model.setdefault(model, _blank()), req, book, effective_off)
            _add(by_kind.setdefault(_kind_of(req.umo), _blank()), req, book, effective_off)
            plugin_key = (req.plugin_id or "").strip()
            _add(by_plugin.setdefault(plugin_key, _blank()), req, book, effective_off)
            if req.at:
                _add(by_hour[req.at.hour], req, book, effective_off)

        cid = getattr(req, "cid", "") or ""
        if cid:
            bucket = by_session.setdefault(
                cid, {"requests": 0, "cost": 0.0, "hit": 0, "miss": 0, "last": None}
            )
            bucket["requests"] += 1
            bucket["hit"] += req.hit
            bucket["miss"] += req.miss
            if req.at and (bucket["last"] is None or req.at > bucket["last"]):
                bucket["last"] = req.at
            price = book.for_model(req.model)
            factor = effective_off.factor(req.at)
            bucket["cost"] += (
                req.miss * price.miss + req.hit * price.hit + req.out * price.out
            ) * factor

        if in_window and req.seconds > 0:
            latencies.append(req.seconds)
        if in_window and not req.ok:
            failures.append(
                (
                    req.at,
                    {
                        "at": ctx_core._fmt_time(req.at, now),
                        "model": req.model or "未记录",
                        "status": req.status or "?",
                        "kind": _kind_of(req.umo),
                        "source": _source_label(req.plugin_id),
                    },
                )
            )

    failures.sort(key=lambda pair: pair[0] or datetime.min, reverse=True)
    recent_failures = [item for _, item in failures[: max(0, int(limit_failures))]]

    session_payload = {}
    for cid, item in by_session.items():
        ctx = item["hit"] + item["miss"]
        session_payload[cid] = {
            "requests_total": item["requests"],
            "cost_total": round(item["cost"], 6),
            "rate_total": round(item["hit"] / ctx * 100, 1) if ctx else 0.0,
            "last_at": ctx_core._fmt_time(item["last"], now),
        }

    series = _day_series_range(by_day, window_start, window_end)
    series_cost = sum(item["cost"] for item in series)
    window_cost_raw = window_b["cost"]

    models = sorted(
        ({"model": name, **_finish(item)} for name, item in by_model.items()),
        key=lambda item: (-item["cost"], -item["requests"]),
    )
    for item in models:
        item["share"] = round(item["cost"] / window_cost_raw * 100, 1) if window_cost_raw > 0 else 0.0

    kinds = sorted(
        ({"kind": name, **_finish(item)} for name, item in by_kind.items()),
        key=lambda item: (-item["cost"], -item["requests"]),
    )
    for item in kinds:
        item["share"] = round(item["cost"] / window_cost_raw * 100, 1) if window_cost_raw > 0 else 0.0

    plugins = sorted(
        (
            {
                "plugin_id": pid,
                "source": _source_label(pid),
                "is_main": not pid,
                **_finish(item),
            }
            for pid, item in by_plugin.items()
        ),
        key=lambda item: (-item["cost"], -item["requests"]),
    )
    for item in plugins:
        item["share"] = round(item["cost"] / window_cost_raw * 100, 1) if window_cost_raw > 0 else 0.0

    single_day = window_start == window_end
    peak_hour_flags = configured_off.peak_hours()
    # 单日模式下精确按该日是否工作日判定每小时是否峰时（如周末/节假日全天谷时）
    single_day_workday = configured_off.is_workday(window_start) if single_day else True
    hours = []
    for hour, bucket in enumerate(by_hour):
        item = _finish(bucket)
        hours.append(
            {
                "hour": hour,
                "label": f"{hour:02d}:00",
                **item,
                "is_peak_hour": (
                    peak_hour_flags[hour] and single_day_workday
                    if configured_off.enabled
                    else False
                ),
            }
        )

    today_fin = _finish(today_b)
    week_fin = _finish(week_b)
    week_fin["start"] = week_start.isoformat()
    week_fin["end"] = today_date.isoformat()
    week_fin["range_label"] = (
        f"{week_start.month}/{week_start.day}–{today_date.month}/{today_date.day}"
        if week_start != today_date
        else f"{today_date.month}/{today_date.day} (周一)"
    )

    month_fin = _finish(month_b)
    month_fin["start"] = month_start.isoformat()
    month_fin["end"] = today_date.isoformat()
    month_fin["range_label"] = f"{today_date.month}月"

    all_fin = _finish(all_b)
    all_fin["since"] = first_date.isoformat() if first_date else ""
    all_fin["active_days"] = len(by_day)

    daily_used = today_fin["cost"]
    month_used = month_fin["cost"]
    budget = {
        "daily": round(float(daily_budget or 0), 4),
        "daily_used": daily_used,
        "daily_rate": round(daily_used / daily_budget * 100, 1) if daily_budget else 0.0,
        "monthly": round(float(monthly_budget or 0), 4),
        "monthly_used": month_used,
        "monthly_rate": round(month_used / monthly_budget * 100, 1) if monthly_budget else 0.0,
    }

    return {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today_date.isoformat(),
        "days": days_window,
        "range": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "days": days_window,
            "single_day": single_day,
            "is_workday": single_day_workday,
            "custom": is_custom_range,
            "label": _range_label(window_start, window_end, today_date, is_custom_range),
        },
        "basis": basis,
        "basis_label": basis_label(basis),
        "peak": peak_state(now, configured_off, applied=effective_off.enabled),
        "budget": budget,
        "all": all_fin,
        "today": today_fin,
        "week": week_fin,
        "month": month_fin,
        "window": {**_finish(window_b), "cost_series": round(series_cost, 6)},
        "series": series,
        "by_model": models,
        "by_kind": kinds,
        "by_plugin": plugins,
        "by_hour": hours,
        "failures": recent_failures,
        "latency": {
            "avg": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            "p50": round(_percentile(latencies, 0.5), 2),
            "p95": round(_percentile(latencies, 0.95), 2),
            "n": len(latencies),
        },
        "sessions": session_payload,
        "prices": {
            "miss": prices.miss * 1_000_000,
            "hit": prices.hit * 1_000_000,
            "out": prices.out * 1_000_000,
        },
    }


# ---------------------------------------------------------------- 聊天文本


def _peak_note(bucket: dict, short: bool = False) -> str:
    """有峰谷折扣时补一句：原价多少、谷时省了多少。"""
    saved = float(bucket.get("peak_saved") or 0.0)
    if saved <= 0.000001:
        return ""
    if short:
        return f"（谷时省 {ctx_core._money(saved)}）"
    return f"（原价 {ctx_core._money(bucket.get('gross', 0))}，谷时省 {ctx_core._money(saved)}）"


def _brief(summary: dict) -> str:
    today = summary.get("today", {})
    week = summary.get("week", {})
    month = summary.get("month", {})
    all_time = summary.get("all", {})
    lines = [
        f"今日 {ctx_core._money(today.get('cost', 0))}{_peak_note(today)}（{today.get('requests', 0)} 次）"
        f" · 本周 {ctx_core._money(week.get('cost', 0))}"
        f" · 本月 {ctx_core._money(month.get('cost', 0))}"
        f" · 累计 {ctx_core._money(all_time.get('cost', 0))}"
    ]
    budget = summary.get("budget") or {}
    budget_parts = []
    if budget.get("daily"):
        budget_parts.append(
            f"日预算 {ctx_core._money(budget['daily_used'])} / {ctx_core._money(budget['daily'])}"
            f"（{budget['daily_rate']:.0f}%）"
        )
    if budget.get("monthly"):
        budget_parts.append(
            f"月预算 {ctx_core._money(budget['monthly_used'])} / {ctx_core._money(budget['monthly'])}"
            f"（{budget['monthly_rate']:.0f}%）"
        )
    if budget_parts:
        lines.append(" · ".join(budget_parts))
    peak = summary.get("peak") or {}
    if peak.get("enabled"):
        suffix = f"（谷时 {peak['discount'] * 10:g} 折）" if peak.get("applied", True) else "（原价口径未打折）"
        lines.append(f"当前{peak['label']}，{peak['until']} 后切换{suffix}")
    return "\n".join(lines)


def render_brief(summary: dict) -> str:
    """当前会话命令末尾那一小段：今日 / 本周 / 本月 / 累计 + 预算。"""
    return _brief(summary)


def render_stats(summary: dict, days: int) -> str:
    window = summary.get("window", {})
    all_time = summary.get("all", {})
    span = max(1, int(days))
    lines = [
        (
            "【费用统计】今天" if span == 1 else f"【费用统计】近 {span} 天"
        ) + f" · {basis_label(summary.get('basis', 'official'))}",
        (
            f"请求 {ctx_core._n(window.get('requests'))} 次"
            f" · 上下文 {ctx_core._n(window.get('ctx'))}"
            f" · 输出 {ctx_core._n(window.get('out'))}"
            f" · 缓存命中 {ctx_core._pct(window.get('hit', 0), window.get('ctx', 0))}"
        ),
        (
            f"花费 {ctx_core._money(window.get('cost', 0))}{_peak_note(window, short=True)}"
            f" · 缓存省下 {ctx_core._money(window.get('saved', 0))}"
            f" · 全未命中约 {ctx_core._money(window.get('nocache', 0))}"
        ),
    ]
    models = summary.get("by_model") or []
    if models:
        top = models[:3]
        lines.append(
            "模型 "
            + " · ".join(
                f"{item['model']} {ctx_core._n(item['requests'])} 次 {ctx_core._money(item['cost'])}"
                for item in top
            )
        )
    latency = summary.get("latency") or {}
    if latency.get("n"):
        lines.append(
            f"延迟 平均 {latency['avg']:.1f}s · P50 {latency['p50']:.1f}s · P95 {latency['p95']:.1f}s"
        )
    if window.get("fail"):
        lines.append(f"失败 {ctx_core._n(window.get('fail'))} 次")
    lines.append(_brief(summary))
    lines.append(f"累计共 {ctx_core._n(all_time.get('requests'))} 次请求、{ctx_core._money(all_time.get('cost', 0))}")
    return "\n".join(lines)


def render_help_extra() -> str:
    return (
        "/上下文今日      今天花了多少、几个请求\n"
        "/上下文统计      最近 stats_days 天（默认 14）的汇总\n"
    )
