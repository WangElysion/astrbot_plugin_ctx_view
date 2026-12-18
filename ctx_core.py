"""「看上下文」核心逻辑：读 AstrBot 的 data_v4.db，算上下文大小、缓存命中与花费。

纯标准库实现，不 import astrbot，插件与命令行脚本共用同一份逻辑。

AstrBot 4.30 起会话改成事件溯源存储，旧的 conversations 表没了：
  conversations_v3     会话元数据（conversation_id / umo / title / updated_at）
  conversation_events  事件流（message.appended / context.rebased …）
  provider_stats       4.30.2 之前的每轮 token 明细（已废弃，仅剩历史数据）
  chat_request_stats   4.30.2 起的每次上游请求明细（原生对话 + 插件侧调用）

于是：
  当前上下文 token = 该会话最新一条统计记录的 未命中 + 命中
  消息条数         = 最近一次 context.rebased 快照长度 + 之后新增的 message.appended
"""

from __future__ import annotations

import glob
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

# 折扣函数：给一个本地时刻，返回该时刻的计价系数（谷时 0.5，峰时 1.0）。
# ctx_stats 里的 OffPeak.factor 就是这种形状；ctx_core 不 import ctx_stats，
# 所以由调用方（插件）把它传进来，避免循环导入。
Factor = Callable[[datetime | None], float]
PriceResolver = Callable[[str], "Prices"]

DB_FILENAME = "data_v4.db"

# 2026-11-02 起的价格：未命中输入 / 命中输入 / 输出（元每 token）
PRICE_MISS = 2.0 / 1_000_000
PRICE_HIT = 0.04 / 1_000_000
PRICE_OUT = 8.0 / 1_000_000

_DEFAULT_LOCAL_OFFSET = timedelta(hours=8)


def _local_offset() -> timedelta:
    """取本机 UTC 偏移；异常时回退东八区。"""
    try:
        offset = datetime.now().astimezone().utcoffset()
        if offset is not None:
            return offset
    except Exception:  # noqa: BLE001
        pass
    return _DEFAULT_LOCAL_OFFSET


LOCAL_OFFSET = _local_offset()

_KIND_LABEL = {
    "FriendMessage": "私聊",
    "GroupMessage": "群聊",
    "GuildMessage": "频道",
}


# ---------------------------------------------------------------- 价格与格式


@dataclass(frozen=True)
class Prices:
    miss: float = PRICE_MISS
    hit: float = PRICE_HIT
    out: float = PRICE_OUT

    def cost(self, miss: int, hit: int, out: int) -> float:
        return miss * self.miss + hit * self.hit + out * self.out


def _resolve_prices(prices: Prices, price_for: PriceResolver | None, model: str) -> Prices:
    """按模型取单价；未提供解析函数或调用失败时回退默认单价。"""
    if price_for is None:
        return prices
    try:
        resolved = price_for(model)
        return resolved if isinstance(resolved, Prices) else prices
    except Exception:  # noqa: BLE001
        return prices


def _discount(factor: Factor | None, at: datetime | None) -> float:
    """取这一次请求的计价系数（谷时 0.5、峰时 1.0）。

    没给折扣函数（旧调用方、原价口径）就按 1.0；折扣函数自己出错也不拖垮整张表。
    """
    if factor is None:
        return 1.0
    try:
        return max(0.0, min(1.0, float(factor(at))))
    except Exception:  # noqa: BLE001 - 折扣算错最多是价格不准，不该整页报错
        return 1.0


def _n(value: float | int | None) -> str:
    """千分位整数。"""
    return f"{int(value or 0):,}"


def _money(value: float) -> str:
    if value <= 0:
        return "¥0"
    if value < 0.01:
        return f"¥{value:.4f}"
    if value < 1:
        return f"¥{value:.3f}".rstrip("0").rstrip(".")
    return f"¥{value:.2f}"


def _pct(part: float, whole: float) -> str:
    if not whole:
        return "0%"
    return f"{part / whole * 100:.1f}%"


# ---------------------------------------------------------------- 时间处理


def _parse_dt(value: object) -> datetime | None:
    """把库里的时间字符串解析成 naive datetime。

    如果字符串明确携带时区信息（如 +08:00 或 Z），统一转为 UTC naive，
    再由上层按 store_local 逻辑处理；不带时区的保持原样。
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    # 优先走标准 ISO 解析，正确处理带时区偏移和微秒
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        pass
    text = raw.replace("T", " ").split("+")[0].rstrip("Zz")
    for fmt, size in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        try:
            return datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    try:
        row = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _has_ledger(con: sqlite3.Connection) -> bool:
    """4.30.2 起才有 chat_request_stats；老库只有 provider_stats。"""
    return _has_table(con, "chat_request_stats")


def _has_provider_stats(con: sqlite3.Connection) -> bool:
    return _has_table(con, "provider_stats")


def _store_is_local(con: sqlite3.Connection) -> bool:
    """AstrBot 的 created_at 存 UTC；万一某个版本改成存本地时间，用最新一条判断。"""
    sources = []
    if _has_provider_stats(con):
        sources.append("SELECT created_at FROM provider_stats WHERE agent_type = 'internal'")
    if _has_ledger(con):
        sources.append("SELECT created_at FROM chat_request_stats")
    if not sources:
        return False
    try:
        row = con.execute(
            "SELECT MAX(created_at) FROM (" + " UNION ALL ".join(sources) + ")"
        ).fetchone()
    except sqlite3.Error:
        return False
    latest = _parse_dt(row[0] if row else None)
    if latest is None:
        return False
    offset = _local_offset()
    if offset <= timedelta(hours=1):
        return False
    # 若把本地时间当成 UTC 看，会比当前 UTC 晚约 offset，这里用 1 小时做分界
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    return latest - utc_now > timedelta(hours=1)


def _local(dt: datetime | None, store_local: bool) -> datetime | None:
    if dt is None:
        return None
    return dt if store_local else dt + _local_offset()


def _fmt_time(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "—"
    now = now or datetime.now()
    if dt.year == now.year:
        return dt.strftime("%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- 数据结构


_OK_STATUS = {"completed", "success", "ok", ""}


@dataclass
class Stat:
    """一次请求的 token 明细。"""

    at: datetime | None
    miss: int
    hit: int
    out: int
    model: str = ""
    status: str = "completed"
    plugin_id: str = ""

    @property
    def ctx(self) -> int:
        return self.miss + self.hit

    @property
    def total(self) -> int:
        return self.ctx + self.out

    @property
    def rate(self) -> float:
        return self.hit / self.ctx if self.ctx else 0.0

    @property
    def ok(self) -> bool:
        return (self.status or "").strip().lower() in _OK_STATUS

    def cost(self, prices: Prices) -> float:
        return prices.cost(self.miss, self.hit, self.out)


@dataclass
class Session:
    cid: str
    umo: str
    title: str
    updated: datetime | None
    messages: int
    chars: int
    last: Stat | None = None


# ---------------------------------------------------------------- 读数据库


# ---------------------------------------------------------------- 找数据库


def find_db() -> str:
    """按可靠程度依次尝试：AstrBot 自己的路径 → launcher 实例目录 → 当前目录。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        candidate = Path(get_astrbot_data_path()) / DB_FILENAME
        if candidate.is_file():
            return str(candidate)
    except Exception:  # noqa: BLE001 - 命令行里没有 astrbot 就算了
        pass

    patterns = [
        str(Path.home() / ".astrbot_launcher" / "instances" / "*" / "core" / "data" / DB_FILENAME),
        str(Path.cwd() / "data" / DB_FILENAME),
        str(Path.cwd() / "core" / "data" / DB_FILENAME),
    ]
    found: list[str] = []
    for pattern in patterns:
        found.extend(glob.glob(pattern))
    if not found:
        return ""
    return max(found, key=os.path.getmtime)


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到数据库：{path}")
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        con.execute("PRAGMA temp_store = MEMORY")
        con.execute("SELECT 1 FROM conversations_v3 LIMIT 1").fetchone()
    except sqlite3.Error:
        con = sqlite3.connect(str(path.resolve()), timeout=5.0)
        con.execute("PRAGMA temp_store = MEMORY")
    con.row_factory = sqlite3.Row
    return con


_SESSIONS_SQL = """
WITH rebased_seq AS (
    SELECT conversation_ref, MAX(seq) AS base_seq
    FROM conversation_events
    WHERE type = 'context.rebased'
    GROUP BY conversation_ref
),
rebased AS (
    SELECT
        r.conversation_ref,
        r.seq                                                  AS base_seq,
        COALESCE(json_array_length(r.payload, '$.messages'), 0) AS base_msgs,
        COALESCE(length(r.payload), 0)                         AS base_chars
    FROM conversation_events r
    JOIN rebased_seq s
      ON s.conversation_ref = r.conversation_ref AND s.base_seq = r.seq
    WHERE r.type = 'context.rebased'
),
appended AS (
    SELECT
        e.conversation_ref,
        COUNT(*)                           AS new_msgs,
        COALESCE(SUM(length(e.payload)), 0) AS new_chars
    FROM conversation_events e
    LEFT JOIN rebased_seq s ON s.conversation_ref = e.conversation_ref
    WHERE e.type = 'message.appended'
      AND e.seq > COALESCE(s.base_seq, -1)
    GROUP BY e.conversation_ref
)
SELECT
    c.conversation_id                   AS cid,
    c.umo                               AS umo,
    c.title                             AS title,
    c.updated_at                        AS updated_at,
    COALESCE(r.base_msgs, 0)            AS base_msgs,
    COALESCE(r.base_chars, 0)           AS base_chars,
    COALESCE(a.new_msgs, 0)             AS new_msgs,
    COALESCE(a.new_chars, 0)            AS new_chars
FROM conversations_v3 c
LEFT JOIN rebased r ON r.conversation_ref = c.id
LEFT JOIN appended a ON a.conversation_ref = c.id
ORDER BY c.updated_at DESC
"""


def _latest_stats_sql(con: sqlite3.Connection) -> str | None:
    """每个会话最新一条有效请求（有 token 记录）；避免失败/中断请求把上下文清零。"""
    parts = []
    if _has_ledger(con):
        parts.append(
            "SELECT conversation_id AS cid, created_at,"
            "       token_input_other AS miss, token_input_cached AS hit,"
            "       token_output AS out, provider_model AS model,"
            "       status, COALESCE(plugin_id, '') AS plugin_id"
            "  FROM chat_request_stats"
            " WHERE conversation_id IS NOT NULL AND conversation_id <> ''"
            "   AND (COALESCE(token_input_other, 0) + COALESCE(token_input_cached, 0)) > 0"
        )
    if _has_provider_stats(con):
        parts.append(
            "SELECT conversation_id AS cid, created_at,"
            "       token_input_other AS miss, token_input_cached AS hit,"
            "       token_output AS out, provider_model AS model,"
            "       status, '' AS plugin_id"
            "  FROM provider_stats"
            " WHERE conversation_id IS NOT NULL AND conversation_id <> ''"
            "   AND agent_type = 'internal'"
            "   AND (COALESCE(token_input_other, 0) + COALESCE(token_input_cached, 0)) > 0"
        )
    if not parts:
        return None
    union_sql = "\n    UNION ALL\n    ".join(parts)
    return (
        f"WITH u AS (\n    {union_sql}\n),\n"
        "ranked AS (\n"
        "    SELECT u.*, ROW_NUMBER() OVER (PARTITION BY cid ORDER BY created_at DESC) AS rn\n"
        "    FROM u\n"
        ")\n"
        "SELECT cid, created_at, miss, hit, out, model, status, plugin_id FROM ranked WHERE rn = 1"
    )


def fetch_sessions(con: sqlite3.Connection, store_local: bool | None = None) -> list[Session]:
    if store_local is None:
        store_local = _store_is_local(con)
    latest: dict[str, Stat] = {}
    stats_sql = _latest_stats_sql(con)
    if stats_sql:
        for row in con.execute(stats_sql):
            latest[str(row["cid"])] = Stat(
                at=_local(_parse_dt(row["created_at"]), store_local),
                miss=int(row["miss"] or 0),
                hit=int(row["hit"] or 0),
                out=int(row["out"] or 0),
                model=str(row["model"] or ""),
                status=str(row["status"] or ""),
                plugin_id=str(row["plugin_id"] or ""),
            )

    sessions: list[Session] = []
    for row in con.execute(_SESSIONS_SQL):
        cid = str(row["cid"] or "")
        sessions.append(
            Session(
                cid=cid,
                umo=str(row["umo"] or ""),
                title=str(row["title"] or ""),
                updated=_local(_parse_dt(row["updated_at"]), store_local),
                messages=int(row["base_msgs"] or 0) + int(row["new_msgs"] or 0),
                chars=int(row["base_chars"] or 0) + int(row["new_chars"] or 0),
                last=latest.get(cid),
            )
        )
    return sessions


def fetch_recent(
    con: sqlite3.Connection, cid: str, limit: int = 3, store_local: bool | None = None
) -> list[Stat]:
    if store_local is None:
        store_local = _store_is_local(con)
    parts = []
    params: list[object] = []
    if _has_ledger(con):
        parts.append(
            "SELECT created_at, token_input_other AS miss, token_input_cached AS hit,"
            "       token_output AS out, provider_model AS model,"
            "       status, COALESCE(plugin_id, '') AS plugin_id"
            "  FROM chat_request_stats WHERE conversation_id = ?"
        )
        params.append(cid)
    if _has_provider_stats(con):
        parts.append(
            "SELECT created_at, token_input_other AS miss, token_input_cached AS hit,"
            "       token_output AS out, provider_model AS model,"
            "       status, '' AS plugin_id"
            "  FROM provider_stats"
            " WHERE conversation_id = ? AND agent_type = 'internal'"
        )
        params.append(cid)
    if not parts:
        return []
    params.append(max(1, int(limit)))
    if len(parts) == 1:
        sql = f"{parts[0]} ORDER BY created_at DESC LIMIT ?"
    else:
        sql = f"SELECT * FROM ({' UNION ALL '.join(parts)}) ORDER BY created_at DESC LIMIT ?"
    rows = con.execute(sql, tuple(params)).fetchall()
    return [
        Stat(
            at=_local(_parse_dt(row["created_at"]), store_local),
            miss=int(row["miss"] or 0),
            hit=int(row["hit"] or 0),
            out=int(row["out"] or 0),
            model=str(row["model"] or ""),
            status=str(row["status"] or ""),
            plugin_id=str(row["plugin_id"] or ""),
        )
        for row in rows
    ]


def pick_session(sessions: list[Session], cid: str | None, umo: str | None) -> Session | None:
    """优先按当前会话 id 找；找不到就退到该 umo 最近一次活动。"""
    if cid:
        for s in sessions:
            if s.cid == cid:
                return s
    if umo:
        for s in sessions:
            if s.umo == umo:
                return s
    return sessions[0] if sessions else None


# ---------------------------------------------------------------- 结构化数据（给网页视图）


def _stat_payload(
    stat: Stat,
    prices: Prices,
    factor: Factor | None = None,
    *,
    price_for: PriceResolver | None = None,
    now: datetime | None = None,
) -> dict:
    """一次请求的明细，前端直接拿去画表。"""
    p = _resolve_prices(prices, price_for, stat.model)
    ratio = _discount(factor, stat.at)
    gross = stat.cost(p)
    return {
        "at": _fmt_time(stat.at, now),
        "at_ts": int(stat.at.timestamp()) if stat.at else None,
        "ctx": stat.ctx,
        "miss": stat.miss,
        "hit": stat.hit,
        "out": stat.out,
        "rate": round(stat.rate * 100, 1),
        "cost": round(gross * ratio, 6),
        "cost_gross": round(gross, 6),
        "cost_miss": round(p.cost(stat.ctx, 0, stat.out) * ratio, 6),
        "model": stat.model,
        "status": stat.status or "completed",
        "ok": stat.ok,
        "factor": round(ratio, 4),
    }


def _session_payload(
    session: Session,
    prices: Prices,
    factor: Factor | None = None,
    *,
    price_for: PriceResolver | None = None,
    now: datetime | None = None,
) -> dict:
    """一个会话的概览；没有请求记录时给按字数的粗略估算。"""
    bits = (session.umo or "").split(":")
    kind = _KIND_LABEL.get(bits[1], bits[1]) if len(bits) > 1 else ""
    payload = {
        "cid": session.cid,
        "umo": session.umo,
        "title": session.title,
        "label": session_label(session),
        "kind": kind,
        "updated": _fmt_time(session.updated, now),
        "updated_ts": int(session.updated.timestamp()) if session.updated else None,
        "messages": session.messages,
        "chars": session.chars,
        "estimated_ctx": session.chars // 2,
        "has_stats": session.last is not None,
        "estimated": session.last is None,
    }
    if session.last is None:
        payload.update(
            {
                "at": None,
                "at_ts": None,
                "ctx": None,
                "miss": None,
                "hit": None,
                "out": None,
                "rate": None,
                "cost": None,
                "cost_gross": None,
                "cost_miss": None,
                "model": "",
                "status": "",
                "ok": True,
                "factor": None,
            }
        )
    else:
        payload.update(_stat_payload(session.last, prices, factor, price_for=price_for, now=now))
    return payload


def collect(
    db_path: str | Path,
    cid: str | None = None,
    umo: str | None = None,
    *,
    prices: Prices = Prices(),
    price_for: PriceResolver | None = None,
    factor: Factor | None = None,
    max_ctx: int = 0,
    recent: int = 10,
    limit: int = 200,
) -> dict:
    """一次取全：会话列表 + 选中会话的最近请求明细。

    插件网页视图调这个，返回纯 JSON 可序列化的 dict。
    """
    now = datetime.now()
    con = connect(db_path)
    try:
        store_local = _store_is_local(con)
        sessions = fetch_sessions(con, store_local=store_local)
        selected = pick_session(sessions, cid, umo)
        stats: list[Stat] = []
        if selected is not None:
            stats = fetch_recent(con, selected.cid, limit=max(1, int(recent)), store_local=store_local)
            latest_valid = next((s for s in stats if s.ctx > 0), None)
            if latest_valid is not None:
                selected.last = latest_valid
        items = [
            _session_payload(s, prices, factor, price_for=price_for, now=now)
            for s in sessions[: max(1, int(limit))]
        ]
        detail = None
        if selected is not None:
            detail = _session_payload(selected, prices, factor, price_for=price_for, now=now)
            detail["recent"] = [
                _stat_payload(s, prices, factor, price_for=price_for, now=now) for s in stats
            ]
        return {
            "db": str(db_path),
            "now": now.strftime("%Y-%m-%d %H:%M:%S"),
            "max_ctx": int(max_ctx or 0),
            "prices": {
                "miss": prices.miss * 1_000_000,
                "hit": prices.hit * 1_000_000,
                "out": prices.out * 1_000_000,
            },
            "total": len(sessions),
            "sessions": items,
            "selected": detail,
        }
    finally:
        con.close()


# ---------------------------------------------------------------- 渲染文本


def session_label(session: Session) -> str:
    bits = (session.umo or "").split(":")
    kind = _KIND_LABEL.get(bits[1], bits[1]) if len(bits) > 1 else ""
    sid = bits[2] if len(bits) > 2 else ""
    title = (session.title or "").strip()
    if title and not title.startswith(("群聊", "私聊", "频道")):
        return f"{title}（{kind} {sid}）" if kind else title
    return f"{kind} {sid}".strip() or (session.umo or "未知会话")


def render_current(
    session: Session,
    recent: list[Stat],
    prices: Prices = Prices(),
    max_ctx: int = 0,
    show_model: bool = False,
    factor: Factor | None = None,
    price_for: PriceResolver | None = None,
) -> str:
    now = datetime.now()
    lines = [f"【上下文】{session_label(session)}"]

    meta = []
    if session.updated:
        meta.append(f"更新 {_fmt_time(session.updated, now)}")
    meta.append(f"{_n(session.messages)} 条消息")
    lines.append(" · ".join(meta))

    last = session.last
    if last is None:
        estimate = session.chars // 2
        lines.append("这个会话还没有请求记录")
        if estimate:
            lines.append(f"按消息内容估算，上下文大约 {_n(estimate)} token")
        return "\n".join(lines)

    last_prices = _resolve_prices(prices, price_for, last.model)
    last_ratio = _discount(factor, last.at)

    lines.append(
        f"上次请求：上下文 {_n(last.ctx)} + 输出 {_n(last.out)} = {_n(last.total)} token"
    )
    lines.append(f"缓存命中 {_n(last.hit)}（{_pct(last.hit, last.ctx)}），未命中 {_n(last.miss)}")

    price_line = f"这一次 {_money(last.cost(last_prices) * last_ratio)}"
    if last_ratio < 0.999:
        price_line += f"（谷时 {last_ratio * 10:g} 折）"
    price_line += f" · 全未命中约 {_money(last_prices.cost(last.ctx, 0, last.out) * last_ratio)}"
    if max_ctx:
        price_line += f" · 上限 {_n(max_ctx)}，用了 {_pct(last.ctx, max_ctx)}"
    lines.append(price_line)

    if recent and len(recent) > 1:
        lines.append("")
        lines.append(f"最近 {len(recent)} 次")
        for stat in recent:
            at = stat.at.strftime("%H:%M") if stat.at and stat.at.date() == now.date() else _fmt_time(stat.at, now)
            if not stat.ok and stat.ctx == 0:
                line = f"{at}  [{stat.status or '失败'}] 无 token 记录"
            else:
                sp = _resolve_prices(prices, price_for, stat.model)
                sr = _discount(factor, stat.at)
                line = (
                    f"{at}  上下文 {_n(stat.ctx)}  命中 {_pct(stat.hit, stat.ctx)}"
                    f"  输出 {_n(stat.out)}  {_money(stat.cost(sp) * sr)}"
                )
            if show_model and stat.model:
                line += f"  {stat.model}"
            lines.append(line)

    lines.append("")
    lines.append("发「/上下文全部」看所有会话")
    return "\n".join(lines)


def render_all(
    sessions: list[Session],
    prices: Prices = Prices(),
    limit: int = 15,
    current_cid: str | None = None,
) -> str:
    if not sessions:
        return "【上下文】还没有任何会话记录。"

    lines = [f"【上下文】共 {len(sessions)} 个会话，按最近活动排序"]
    for session in sessions[: max(1, int(limit))]:
        mark = "▶ " if session.cid == current_cid else "  "
        when = _fmt_time(session.updated)
        if session.last:
            size = f"上下文 {_n(session.last.ctx)}"
            hit = f"命中 {_pct(session.last.hit, session.last.ctx)}"
        else:
            size = f"上下文 ≈{_n(session.chars // 2)}"
            hit = "无请求记录"
        lines.append(
            f"{mark}{when}  {_n(session.messages)} 条  {size}  {hit}  {session_label(session)}"
        )
    if len(sessions) > limit:
        lines.append(f"…还有 {len(sessions) - limit} 个更早的会话")
    lines.append("")
    lines.append("发「/上下文」只看当前会话")
    return "\n".join(lines)


def render_help() -> str:
    return (
        "【看上下文】读 AstrBot 的 data_v4.db，看会话有多大、缓存命中多少、这次花了多少钱\n"
        "\n"
        "/上下文          当前会话：消息条数、上下文 token、命中率、花费\n"
        "/上下文今日      今天一共花了多少、几个请求\n"
        "/上下文统计      最近几天的花费、命中率、模型分布（默认 14 天）\n"
        "/上下文全部      所有会话按最近活动排序\n"
        "/上下文帮助      就是这条\n"
        "\n"
        "口径：上下文 = 上一次有效请求的「未命中 + 命中」token；本周按自然周（周一至今）统计；"
        "花费按插件配置的单价与峰谷规则计算（默认 ¥2 / ¥0.04 / ¥8 每百万）。\n"
        "网页视图在面板侧栏「扩展功能 → 看上下文」，有每日趋势、模型/渠道/来源/时段拆分。"
    )


def build_report(
    db_path: str | Path,
    cid: str | None = None,
    umo: str | None = None,
    *,
    mode: str = "current",
    prices: Prices = Prices(),
    price_for: PriceResolver | None = None,
    factor: Factor | None = None,
    max_ctx: int = 0,
    recent: int = 3,
    limit: int = 15,
    show_model: bool = False,
    current_cid: str | None = None,
) -> str:
    """一次性入口：打开库、取数据、渲染。插件与命令行都调它。"""
    con = connect(db_path)
    try:
        store_local = _store_is_local(con)
        sessions = fetch_sessions(con, store_local=store_local)
        if mode == "all":
            return render_all(
                sessions,
                prices=prices,
                limit=limit,
                current_cid=current_cid or cid,
            )
        session = pick_session(sessions, cid, umo)
        if session is None:
            return "【上下文】还没有任何会话记录。"
        stats = fetch_recent(con, session.cid, limit=max(recent, 1), store_local=store_local)
        latest_valid = next((s for s in stats if s.ctx > 0), None)
        if latest_valid is not None:
            session.last = latest_valid
        return render_current(
            session,
            stats,
            prices=prices,
            price_for=price_for,
            max_ctx=max_ctx,
            show_model=show_model,
            factor=factor,
        )
    finally:
        con.close()
