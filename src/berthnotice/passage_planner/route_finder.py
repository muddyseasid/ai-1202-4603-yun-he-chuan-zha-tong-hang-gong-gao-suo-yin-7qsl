"""封航后过闸路线检索引擎（M6 扩展）。

决策流程严格遵循调度口径：

1. 从查询解析船舶要求额定吨级（阿拉伯/中文数字、全角 NFKC 兼容）。
2. 复用 M1 词典优先级改判结果：重叠别称只取当前生效窗口内优先级最高的胜出词，
   召回以胜出闸名为准，并保留原词字符区间。
3. 复用 M3 半开检修窗口/目录窗口/授权可见性快照作为封航硬拦截。
4. 额定吨级是永不放宽的硬门槛：不足或不明一律不得放行。
5. 先查直达（同航段 + 胜出闸名 + 吨级）；有合格命中就只列直达闸室。
6. 直达为空再分级放宽：先松「闸名直达」（保留本段，等白班、少走一程），
   再松「航段范围」（允许邻近航段，绕一程赶夜航）；放宽候选按
   「绕航代价 + 等待代价」的综合代价排序，并交代每一步松了什么条件。
7. 全部不合格时返回空清单与全量筛选台账。

纯标准库实现，不直接访问数据库，便于单元测试与 HTTP/CLI 复用。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, time
from typing import Any, Dict, Optional, Sequence, Tuple

from berthnotice.canal_parser.contracts import LockNoticeParsedQuery, LockNoticeTermRule
from berthnotice.canal_parser.voyage_terms import brt_project_nfkc_offsets, brt_select_best_rules
from berthnotice.notice_staging.contracts import LockNoticeCatalogItem
from berthnotice.draft_restriction.contracts import LockNoticeVisibilitySnapshot
from berthnotice.waterlevel_feed.contracts import LockNoticeResolvedSignal
from berthnotice.passage_planner.route_contracts import (
    RELAX_TARGET_NAME,
    RELAX_ZONE_SCOPE,
    REJ_TONNAGE_UNKNOWN,
    REJ_TONNAGE_INSUFFICIENT,
    REJ_NOT_VISIBLE,
    PassageRouteEntry,
    PassageRoutePlan,
    RelaxationStep,
    RouteCitation,
    RouteCost,
    RouteScreeningRow,
    LexiconVerdict,
    RatedTonnage,
    ROUTE_DIRECT_OK,
    ROUTE_RELAXED_OK,
    ROUTE_NO_QUALIFIED_LOCK,
)

# ---------------------------------------------------------------------------
# 吨级解析
# ---------------------------------------------------------------------------

_CN_DIGIT = {
    "零": 0, "〇": 0, "○": 0, "一": 1, "幺": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}

_ARABIC_TON_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(千)?\s*吨")
_CN_TON_RE = re.compile(r"([零〇○一二两三四五六七八九十百千万]+)\s*吨")
_RATING_SUFFIX = "级"

_META_TONNAGE_KEY_HINTS = (
    "rated_tonnage", "tonnage_rating", "rated_t", "rated_capacity",
    "capacity_tonnage", "deadweight", "tonnage", "载重", "吨级", "额定",
)


def cn_number_to_int(text: str) -> Optional[int]:
    """把「三千五百」「十二」「一万二千」之类中文数字转为整数；无法解析返回 None。"""
    if not text:
        return None
    total = 0
    section = 0
    digit = 0
    saw_any = False
    for ch in text:
        if ch in _CN_DIGIT:
            digit = _CN_DIGIT[ch]
            saw_any = True
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            saw_any = True
            if unit >= 10000:
                section = (section + (digit or 1)) * unit
                total += section
                section = 0
            else:
                section += (digit or 1) * unit
            digit = 0
        else:
            return None
    value = total + section + digit
    return int(value) if saw_any and value > 0 else None


def _tonnage_token_to_int(token: str) -> Optional[int]:
    token = token.strip()
    if not token:
        return None
    if token[0].isdigit():
        try:
            return int(round(float(token)))
        except ValueError:
            return None
    return cn_number_to_int(token)


def parse_tonnage_requirement(text: str) -> Optional[int]:
    """从查询文本解析船舶要求额定吨级（吨）。

    兼容 ``3000吨``、``3000吨级``、``3千吨``、``三千吨``、全角 ``３０００吨``。
    多处分歧时取最大数值（按最大船型把关，最安全）。
    """
    if not text:
        return None
    norm = unicodedata.normalize("NFKC", str(text))
    values = []
    for m in _ARABIC_TON_RE.finditer(norm):
        base = float(m.group(1))
        if m.group(2) == "千":
            base *= 1000.0
        if base > 0:
            values.append(int(round(base)))
    for m in _CN_TON_RE.finditer(norm):
        val = cn_number_to_int(m.group(1))
        if val:
            values.append(val)
    return max(values) if values else None


def _coerce_meta_tonnage(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(float(value))) if float(value) > 0 else None
    if isinstance(value, str):
        parsed = parse_tonnage_requirement(value)
        if parsed is not None:
            return parsed
        m = re.search(r"\d+(?:\.\d+)?", unicodedata.normalize("NFKC", value))
        if m:
            num = int(round(float(m.group(0))))
            return num if num > 0 else None
    return None


def resolve_rated_tonnage(lock_entry: LockNoticeCatalogItem) -> RatedTonnage:
    """解析闸室额定吨级。

    优先级：``extra_meta`` 结构化字段 > 标题/标签中的 ``N吨级`` 额定声明 >
    文本中的 ``N吨`` 表述；全部缺失则为「不明」（不得放行）。
    """
    meta = lock_entry.brt_meta or {}
    for raw_key, raw_val in meta.items():
        key = str(raw_key).strip().lower()
        if any(hint in key for hint in _META_TONNAGE_KEY_HINTS):
            ton = _coerce_meta_tonnage(raw_val)
            if ton is not None:
                return RatedTonnage(ton, "extra_meta", (f"meta:{raw_key}={raw_val}",))

    fields = (
        ("title", lock_entry.lockway_title or ""),
        ("tags", " ".join(lock_entry.brt_tags or ())),
        ("code", lock_entry.lockway_code or ""),
    )
    rating_hits: list[Tuple[int, str, str]] = []
    bare_hits: list[Tuple[int, str, str]] = []
    for field_name, blob in fields:
        norm = unicodedata.normalize("NFKC", blob)
        for m in re.finditer(
            r"(\d+(?:\.\d+)?|[零〇○一二两三四五六七八九十百千万]+)\s*吨级", norm
        ):
            ton = _tonnage_token_to_int(m.group(1))
            if ton:
                rating_hits.append((ton, m.group(0).replace(" ", ""), field_name))
        for m in _ARABIC_TON_RE.finditer(norm):
            if norm[m.end():m.end() + 1] == _RATING_SUFFIX:
                continue
            ton = _tonnage_token_to_int(m.group(1))
            if ton and m.group(2) is None:
                bare_hits.append((ton, m.group(0).replace(" ", ""), field_name))
        for m in _CN_TON_RE.finditer(norm):
            if norm[m.end():m.end() + 1] == _RATING_SUFFIX:
                continue
            ton = cn_number_to_int(m.group(1))
            if ton:
                bare_hits.append((ton, m.group(0).replace(" ", ""), field_name))

    if rating_hits:
        top = max(t for t, _, _ in rating_hits)
        evidence = tuple(sorted({f"{f}:{phrase}" for _, phrase, f in rating_hits}))
        return RatedTonnage(top, "rating_pattern", evidence)
    if bare_hits:
        top = max(t for t, _, _ in bare_hits)
        evidence = tuple(sorted({f"{f}:{phrase}" for _, phrase, f in bare_hits}))
        return RatedTonnage(top, "text_pattern", evidence)
    return RatedTonnage(None, "unknown", ())


# ---------------------------------------------------------------------------
# 闸名身份与匹配
# ---------------------------------------------------------------------------

def _name_key(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text))).lower()


def lock_name_keys(lock_entry: LockNoticeCatalogItem) -> Tuple[str, ...]:
    """提取闸室的规范名候选键（标签中的闸名 + 标题/文本中的「…船闸/闸室/水闸」）。"""
    keys = {_name_key(lock_entry.lockway_title)}
    for tag in lock_entry.brt_tags or ():
        if "闸" in tag and "吨" not in tag and "检修" not in tag and "停航" not in tag:
            keys.add(_name_key(tag))
    blob = unicodedata.normalize(
        "NFKC", f"{lock_entry.lockway_title} {' '.join(lock_entry.brt_tags or ())}"
    )
    for m in re.finditer(r"[0-9A-Za-z一-鿿]{2,18}?(?:复线深水船闸|船闸|闸室|水闸|枢纽)", blob):
        keys.add(_name_key(m.group(0)))
    return tuple(k for k in keys if k)


def name_matches_winner(winning_canonical: str, lock_entry: LockNoticeCatalogItem) -> bool:
    """判断闸室是否就是胜出闸名所指的闸室（规范化后相等或互为子串）。"""
    target = _name_key(winning_canonical)
    if not target:
        return False
    blob = _name_key(
        f"{lock_entry.lockway_title} {' '.join(lock_entry.brt_tags or ())} {lock_entry.lockway_code}"
    )
    if target in blob:
        return True
    for key in lock_name_keys(lock_entry):
        if target == key or target in key or key in target:
            return True
    return False


def detect_zone_from_text(query_text: str, items: Sequence[LockNoticeCatalogItem]) -> str:
    """查询未显式给航段时，用目录中的业务分区名在原文里定位（长名优先）。"""
    norm = unicodedata.normalize("NFKC", query_text or "")
    zones = sorted({it.river_reach for it in items if it.river_reach}, key=len, reverse=True)
    for zone in zones:
        if zone and zone in norm:
            return zone
    return ""


def locate_normalized_phrase(
    query_text: str, phrase: str
) -> Optional[Tuple[int, int, str]]:
    """把规范化后的短语映射回原查询的字符区间（兼容 NFKC/全角/组合音标）。"""
    if not query_text or not phrase:
        return None
    cspans, norm_txt, _ = brt_project_nfkc_offsets(query_text)
    key = phrase.strip().lower()
    idx = norm_txt.lower().find(key)
    if idx < 0 or idx + len(key) > len(cspans):
        return None
    orig_start = cspans[idx][0]
    orig_end = cspans[idx + len(key) - 1][1]
    return orig_start, orig_end, query_text[orig_start:orig_end]


def find_tonnage_mentions(query_text: str) -> Tuple[Tuple[int, int, str, int], ...]:
    """定位查询中所有吨级表述的原词区间，返回 (start, end, surface, tons)。"""
    if not query_text:
        return ()
    mentions: list[Tuple[int, int, str, int]] = []
    for m in _ARABIC_TON_RE.finditer(query_text):
        ton = parse_tonnage_requirement(m.group(0))
        if ton:
            mentions.append((m.start(), m.end(), m.group(0), ton))
    for m in _CN_TON_RE.finditer(query_text):
        ton = cn_number_to_int(m.group(1))
        if ton:
            mentions.append((m.start(), m.end(), m.group(0), ton))
    # 同一区间可能被两条正则同时命中，按区间去重保留较大值
    dedup: Dict[Tuple[int, int], Tuple[int, int, str, int]] = {}
    for ment in mentions:
        key = (ment[0], ment[1])
        if key not in dedup or ment[3] > dedup[key][3]:
            dedup[key] = ment
    return tuple(sorted(dedup.values(), key=lambda x: x[0]))


# ---------------------------------------------------------------------------
# 词典优先级改判裁决
# ---------------------------------------------------------------------------

def build_lexicon_verdict(
    parsed: LockNoticeParsedQuery,
    rules: Sequence[LockNoticeTermRule],
    at: str,
) -> Tuple[LexiconVerdict, ...]:
    """对查询中命中词典的原词，按生效窗口 + 优先级给出胜出词条与全部竞争规则。"""
    chosen_map = brt_select_best_rules(rules, at)
    verdicts: list[LexiconVerdict] = []
    for span in parsed.brt_spans:
        if not span.brt_rule_id:
            continue
        source_key = span.brt_normalized.strip()
        active_same_source: list[LockNoticeTermRule] = []
        for rule in rules:
            if rule.brt_eff_start <= at < rule.brt_eff_end:
                _, projected, _ = brt_project_nfkc_offsets(rule.brt_alias_src)
                if projected.strip() == source_key:
                    active_same_source.append(rule)
        active_same_source.sort(key=lambda r: (-r.brt_rule_prio, r.brt_rule_id))
        chosen = active_same_source[0] if active_same_source else chosen_map.get(source_key)
        if chosen is None:
            chosen = next((r for r in rules if r.brt_rule_id == span.brt_rule_id), None)
        if chosen is None:
            continue
        distinct_targets = {r.brt_canon_dst for r in active_same_source}
        verdicts.append(
            LexiconVerdict(
                source_phrase=source_key,
                surface=span.brt_surface,
                orig_start=span.brt_orig_start,
                orig_end=span.brt_orig_end,
                chosen_rule_id=chosen.brt_rule_id,
                chosen_canonical=chosen.brt_canon_dst,
                chosen_priority=int(chosen.brt_rule_prio),
                alternatives=tuple(
                    {
                        "rule_id": r.brt_rule_id,
                        "canonical_phrase": r.brt_canon_dst,
                        "priority": int(r.brt_rule_prio),
                        "equiv_group": r.brt_equiv_grp,
                    }
                    for r in active_same_source
                ),
                overlap_re_adjudicated=len(active_same_source) > 1 and len(distinct_targets) > 1,
            )
        )
    return tuple(verdicts)


# ---------------------------------------------------------------------------
# 班期 / 代价模型
# ---------------------------------------------------------------------------

_NIGHT_KEYWORDS = ("夜航", "夜间", "夜班", "夜放", "通宵", "夜运", "夜闸")
_DAY_KEYWORDS = ("白班", "日班", "白天", "日间", "昼航", "日航", "白日夜航")


def _parse_hhmm(value: Any, default: Tuple[int, int]) -> Tuple[int, int]:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return int(value[0]), int(value[1])
    text = str(value or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if not m:
        return default
    return int(m.group(1)) % 24, int(m.group(2)) % 60


def _wait_to_daily_window(
    now_local: datetime,
    start_hm: Tuple[int, int],
    end_hm: Tuple[int, int],
) -> Tuple[float, bool]:
    """返回距下一个窗口开启的小时数；若当前正处于窗口内返回 (0, True)。"""
    sh, sm = start_hm
    eh, em = end_hm
    start_t = time(sh, sm)
    end_t = time(eh, em)
    if end_t <= start_t:  # 跨夜窗口，如 20:00–次日 06:00
        morning_end = datetime.combine(now_local.date(), end_t)
        evening_start = datetime.combine(now_local.date(), start_t)
        yesterday_evening = evening_start - timedelta(days=1)
        if yesterday_evening <= now_local < morning_end:
            return 0.0, True
        nxt = evening_start if now_local < evening_start else evening_start + timedelta(days=1)
    else:
        start_today = datetime.combine(now_local.date(), start_t)
        end_today = datetime.combine(now_local.date(), end_t)
        if start_today <= now_local < end_today:
            return 0.0, True
        nxt = start_today if now_local < start_today else start_today + timedelta(days=1)
    return max(0.0, (nxt - now_local).total_seconds() / 3600.0), False


def resolve_schedule_profile(
    lock_entry: LockNoticeCatalogItem,
    meta: Dict[str, Any],
) -> Tuple[bool, bool, Tuple[Dict[str, Any], ...]]:
    blob = unicodedata.normalize(
        "NFKC", f"{lock_entry.lockway_title} {' '.join(lock_entry.brt_tags or ())}"
    )
    night_kw = any(k in blob for k in _NIGHT_KEYWORDS) or (
        "夜" in blob and ("放行" in blob or "通航" in blob or "连续" in blob)
    )
    day_kw = any(k in blob for k in _DAY_KEYWORDS)
    night = bool(meta.get("night_capable", night_kw))
    # 默认闸室白天班可通行；显式/关键词表明夜航能力时叠加夜窗口。
    day = bool(meta.get("day_capable", True)) and not bool(meta.get("day_only", False) and not day_kw and not night_kw)
    if meta.get("day_only"):
        day = True
        night = bool(meta.get("night_capable", night_kw))
    windows = tuple(meta.get("operation_windows") or ())
    return night, day, windows


def compute_wait_cost(
    lock_entry: LockNoticeCatalogItem,
    at: str,
    tz_offset_hours: float,
) -> Tuple[float, str, str]:
    """计算到最近可用班期窗口的等待小时数与说明。``extra_meta.wait_hours`` 可显式覆盖。"""
    meta = lock_entry.brt_meta or {}
    if "wait_hours" in meta:
        return float(meta["wait_hours"]), "explicit", str(meta.get("wait_detail", "调度给定等待时长"))
    if "wait_cost_h" in meta:
        return float(meta["wait_cost_h"]), "explicit", str(meta.get("wait_detail", "调度给定等待代价"))

    at_utc = datetime.fromisoformat(at.replace("Z", "+00:00"))
    # 固定偏移换算为本地挂钟时间（ naive ），与每日窗口的 combine 结果可比。
    now_local = at_utc.replace(tzinfo=None) + timedelta(hours=float(tz_offset_hours))
    night, day, windows = resolve_schedule_profile(lock_entry, meta)

    best: Optional[Tuple[float, str, str]] = None
    if windows:
        for win in windows:
            if not isinstance(win, dict):
                continue
            kind = str(win.get("kind", "any"))
            start = _parse_hhmm(win.get("start", "00:00"), (8, 0))
            end = _parse_hhmm(win.get("end", "23:59"), (18, 0))
            wait, open_now = _wait_to_daily_window(now_local, start, end)
            label = "window_open" if open_now else f"next_{kind}_window"
            detail = f"班期窗口 {win.get('start', '08:00')}–{win.get('end', '18:00')}（本地时间）"
            cand = (wait, label, detail)
            if best is None or wait < best[0]:
                best = cand
    else:
        if day:
            wait, open_now = _wait_to_daily_window(now_local, (8, 0), (18, 0))
            if open_now:
                best = (0.0, "day_shift_open", "当前处于白班窗口（本地 08:00–18:00），可立即过闸")
            else:
                best = (wait, "next_day_shift", "等待下一白班（本地 08:00 开班）")
        if night:
            wait, open_now = _wait_to_daily_window(now_local, (20, 0), (6, 0))
            cand = (
                (0.0, "night_window_open", "当前处于夜航窗口（本地 20:00–次日06:00），可立即夜航")
                if open_now
                else (wait, "next_night_window", "可赶下一夜航窗口（本地 20:00 开启）")
            )
            if best is None or cand[0] < best[0]:
                best = cand
    if best is None:
        return 0.0, "all_day", "未声明班期限制，按全天可通行计"
    return best


def build_route_cost(
    lock_entry: LockNoticeCatalogItem,
    zone: str,
    at: str,
    tz_offset_hours: float,
    leg_cost_hours: float,
    quality_score: float,
) -> RouteCost:
    meta = lock_entry.brt_meta or {}
    same_reach = (not zone) or lock_entry.river_reach == zone
    if "detour_legs" in meta:
        legs = max(0, int(meta["detour_legs"]))
    elif same_reach:
        legs = 0
    else:
        legs = max(0, int(meta.get("neighbor_legs", 1)))
    if "detour_cost_h" in meta:
        detour_h = float(meta["detour_cost_h"])
    elif "travel_cost_h" in meta:
        detour_h = float(meta["travel_cost_h"])
    else:
        detour_h = legs * float(leg_cost_hours)

    wait_h, wait_kind, wait_detail = compute_wait_cost(lock_entry, at, tz_offset_hours)
    total = detour_h + wait_h
    leg_desc = "本段航段，无需绕航" if legs == 0 else f"绕到邻近航段多走 {legs} 程"
    rationale = (
        f"{leg_desc}，绕航代价 {detour_h:.1f}h；{wait_detail}，等待代价 {wait_h:.1f}h；"
        f"综合代价 {total:.1f}h（绕航与等待等权计入排序）"
    )
    return RouteCost(
        detour_legs=legs,
        detour_cost_h=detour_h,
        wait_kind=wait_kind,
        wait_hours=wait_h,
        wait_detail=wait_detail,
        quality_score=round(float(quality_score), 6),
        total_cost_h=round(total, 6),
        rationale=rationale,
    )


# ---------------------------------------------------------------------------
# 主规划器
# ---------------------------------------------------------------------------

class PassageRouteFinder:
    """执行「直达 → 分级放宽 → 双侧代价排序」的过闸路线检索。"""

    def __init__(
        self,
        *,
        default_tz_offset_hours: float = 8.0,
        leg_cost_hours: float = 6.0,
        max_routes: int = 10,
    ) -> None:
        self._tz = float(default_tz_offset_hours)
        self._leg_h = float(leg_cost_hours)
        self._max_routes = int(max_routes)

    def plan_passage_route(
        self,
        *,
        query_text: str,
        at: str,
        zone: str,
        parsed: LockNoticeParsedQuery,
        rules: Sequence[LockNoticeTermRule],
        items: Sequence[LockNoticeCatalogItem],
        visibility: LockNoticeVisibilitySnapshot,
        required_tonnage: Optional[int] = None,
        signals: Optional[Dict[str, LockNoticeResolvedSignal]] = None,
        limit: Optional[int] = None,
    ) -> PassageRoutePlan:
        trace: list[str] = []
        eff_limit = max(1, int(limit)) if limit is not None else int(self._max_routes)
        req_ton = required_tonnage if required_tonnage is not None else parse_tonnage_requirement(query_text)
        trace.append(f"route:requirement:required_tonnage={req_ton}")

        effective_zone = (zone or "").strip() or detect_zone_from_text(query_text, items)
        if effective_zone:
            trace.append(f"route:zone:effective={effective_zone}")

        verdict = build_lexicon_verdict(parsed, rules, at)
        for v in verdict:
            trace.append(
                f"route:lexicon:winner={v.source_phrase}->{v.chosen_canonical}"
                f"[{v.chosen_rule_id}:p{v.chosen_priority}]"
                + (":overlap_rejudged" if v.overlap_re_adjudicated else "")
            )
        primary = verdict[0] if verdict else None
        target_name = primary.chosen_canonical if primary else ""

        visible_ids = set(visibility.brt_visible_ids)
        blocked_reason = {d.lock_id: d.brt_block_reason for d in visibility.brt_blocked}
        cap_map = {it.lock_id: resolve_rated_tonnage(it) for it in items}

        # ---- 全量筛选台账（硬门槛：可见性 + 额定吨级） -----------------------
        screening: list[RouteScreeningRow] = []
        tonnage_qualified: list[LockNoticeCatalogItem] = []
        for it in sorted(items, key=lambda x: x.lock_id):
            cap = cap_map[it.lock_id]
            is_visible = it.lock_id in visible_ids
            vis_reasons: Tuple[str, ...] = ()
            if not is_visible:
                reason = blocked_reason.get(it.lock_id, REJ_NOT_VISIBLE)
                vis_reasons = (reason,)
            ton_pass = True
            rej: list[str] = []
            detail = ""
            if req_ton is not None:
                if cap.tonnage is None:
                    ton_pass = False
                    rej.append(REJ_TONNAGE_UNKNOWN)
                    detail = f"闸室额定吨级不明，无法确认是否满足 {req_ton} 吨船要求"
                elif cap.tonnage < req_ton:
                    ton_pass = False
                    rej.append(REJ_TONNAGE_INSUFFICIENT)
                    detail = f"额定 {cap.tonnage}t < 船舶要求 {req_ton}t（证据：{';'.join(cap.evidence[:2]) or cap.source}）"
            if not is_visible:
                rej.append(REJ_NOT_VISIBLE)
            screening.append(
                RouteScreeningRow(
                    lock_id=it.lock_id,
                    title=it.lockway_title,
                    river_reach=it.river_reach,
                    rated_tonnage=cap.tonnage,
                    capacity_source=cap.source,
                    visible=is_visible,
                    visibility_reasons=vis_reasons,
                    tonnage_pass=ton_pass,
                    rejection_codes=tuple(rej),
                    rejection_detail=detail,
                )
            )
            if is_visible and ton_pass:
                tonnage_qualified.append(it)
        trace.append(
            f"route:screening:items={len(items)} visible_tonnage_qualified={len(tonnage_qualified)}"
        )

        def _zone_ok(it: LockNoticeCatalogItem) -> bool:
            return (not effective_zone) or it.river_reach == effective_zone

        def _target_ok(it: LockNoticeCatalogItem) -> bool:
            return (not target_name) or name_matches_winner(target_name, it)

        # ---- 原词位置引用（精确到吨级表述/航段/胜出别名在原查询中的区间） ----
        base_citations: list[RouteCitation] = []
        for start, end, surface, tons in find_tonnage_mentions(query_text):
            if req_ton is None or tons == req_ton:
                base_citations.append(
                    RouteCitation(
                        surface=surface, orig_start=start, orig_end=end,
                        rewritten=str(req_ton if req_ton is not None else tons),
                        role="ship_tonnage",
                    )
                )
        zone_citation: Optional[RouteCitation] = None
        if effective_zone:
            located = locate_normalized_phrase(query_text, effective_zone)
            if located is not None:
                zs, ze, zsurf = located
                zone_citation = RouteCitation(
                    surface=zsurf, orig_start=zs, orig_end=ze,
                    rewritten=effective_zone, role="zone",
                )
        alias_citation: Optional[RouteCitation] = None
        if primary is not None:
            located = locate_normalized_phrase(query_text, primary.source_phrase)
            if located is not None:
                as_, ae, asurf = located
                alias_citation = RouteCitation(
                    surface=asurf, orig_start=as_, orig_end=ae,
                    rewritten=primary.chosen_canonical,
                    rule_id=primary.chosen_rule_id,
                    priority=primary.chosen_priority,
                    role="lock_alias",
                )
            else:
                alias_citation = RouteCitation(
                    surface=primary.surface, orig_start=primary.orig_start,
                    orig_end=primary.orig_end, rewritten=primary.chosen_canonical,
                    rule_id=primary.chosen_rule_id, priority=primary.chosen_priority,
                    role="lock_alias",
                )

        def _citations_for(match_kind: str) -> Tuple[RouteCitation, ...]:
            cites = list(base_citations)
            if zone_citation is not None:
                cites.append(zone_citation)
            if match_kind == "winning_name" and alias_citation is not None:
                cites.append(alias_citation)
            return tuple(cites)

        def _entry(
            it: LockNoticeCatalogItem,
            *,
            phase: str,
            rank_index: int,
            tiers: Tuple[int, ...],
            conds: Tuple[str, ...],
            match_kind: str,
            rank_reason: str,
        ) -> PassageRouteEntry:
            cap = cap_map[it.lock_id]
            margin = None
            if req_ton is not None and cap.tonnage is not None:
                margin = cap.tonnage - req_ton
            night, day, _windows = resolve_schedule_profile(it, it.brt_meta or {})
            quality = float(it.brt_base_score)
            cost = build_route_cost(
                it, effective_zone, at, self._tz, self._leg_h, quality
            )
            sig = signals.get(it.lock_id) if signals else None
            winner_name = target_name if match_kind == "winning_name" else ""
            rule_id = primary.chosen_rule_id if match_kind == "winning_name" and primary else ""
            decision = (
                "ROUTE_DIRECT_RELEASED" if phase == "direct" else "ROUTE_RELAXED_RELEASED"
            )
            return PassageRouteEntry(
                lock_id=it.lock_id,
                lockway_title=it.lockway_title,
                river_reach=it.river_reach,
                rated_tonnage=cap.tonnage,
                capacity_source=cap.source,
                required_tonnage=req_ton,
                tonnage_margin_t=margin,
                phase=phase,
                rank_index=rank_index,
                relaxation_tiers=tiers,
                relaxed_conditions=conds,
                match_kind=match_kind,
                winning_canonical=winner_name,
                rule_id=rule_id,
                night_capable=night,
                day_capable=day,
                citations=_citations_for(match_kind),
                cost=cost,
                rank_reason=rank_reason,
                decision_reason=decision,
                signal_value=float(sig.brt_canon_val) if sig is not None else None,
                signal_source=sig.brt_src_kind if sig is not None else "",
            )

        # ---- 直达阶段 -------------------------------------------------------
        direct_pool = [it for it in tonnage_qualified if _zone_ok(it) and _target_ok(it)]
        trace.append(f"route:direct:qualified={len(direct_pool)}")

        if direct_pool:
            def _direct_sort_key(it: LockNoticeCatalogItem) -> Tuple[float, float, str]:
                bonus = 2.0 if target_name and name_matches_winner(target_name, it) else 0.0
                return (-bonus, -float(it.brt_base_score), it.lock_id)

            direct_sorted = sorted(direct_pool, key=_direct_sort_key)
            entries: list[PassageRouteEntry] = []
            for idx, it in enumerate(direct_sorted[:eff_limit], start=1):
                cap = cap_map[it.lock_id]
                alias_desc = (
                    f"胜出闸名「{target_name}」（规则 {primary.chosen_rule_id}，优先级 {primary.chosen_priority}）"
                    if primary and name_matches_winner(target_name, it)
                    else "查询航段+吨级条件"
                )
                reason = (
                    f"直达合格：{alias_desc}与闸室「{it.lockway_title}」对应；"
                    f"额定 {cap.tonnage}t≥要求 {req_ton}t，且在封航/窗口可见范围内；"
                    f"按名称匹配精度、目录基础分排序第 {idx}。"
                )
                entries.append(
                    _entry(
                        it,
                        phase="direct",
                        rank_index=idx,
                        tiers=(),
                        conds=(),
                        match_kind="winning_name" if target_name and name_matches_winner(target_name, it) else "zone_tonnage",
                        rank_reason=reason,
                    )
                )
            answer = self._direct_answer(effective_zone, req_ton, entries, verdict)
            trace.append("route:decision=direct_only_no_relaxation")
            return PassageRoutePlan(
                outcome_code=ROUTE_DIRECT_OK,
                phase="direct",
                query_text=query_text,
                evaluated_at=at,
                zone=effective_zone,
                required_tonnage=req_ton,
                lexicon_generation=parsed.brt_lex_gen,
                verdict=verdict,
                query_spans=tuple(sp.serialize_brt_span() for sp in parsed.brt_spans),
                steps=(),
                routes=tuple(entries),
                screening=tuple(screening),
                trace=tuple(trace),
                relaxation_summary="直达阶段已有合格闸室，按口径只列直达闸室，未启用任何放宽。",
                ranking_rationale="; ".join(e.rank_reason for e in entries),
                answer=answer,
            )

        # ---- 放宽阶段：分级松条件 -------------------------------------------
        steps: list[RelaxationStep] = []
        relaxed_members: list[Tuple[LockNoticeCatalogItem, Tuple[int, ...], Tuple[str, str], str]] = []
        tier_no = 0

        # Tier 1：松「闸名直达」，保留本段航段（留下等白班、少走一程的方案）
        if target_name:
            tier_no += 1
            t1 = [it for it in tonnage_qualified if _zone_ok(it)]
            steps.append(
                RelaxationStep(
                    tier=tier_no,
                    condition=RELAX_TARGET_NAME,
                    condition_label="闸名直达限定",
                    relaxed_from=f"仅接受胜出闸名「{target_name}」对应的闸室",
                    relaxed_to=f"不再限定闸名，保留航段「{effective_zone or '全部'}」，接受本段内所有吨级合格闸室",
                    reason="直达阶段没有同时满足胜出闸名与吨级门槛的可见闸室（目标闸可能正处封航检修或目录无同名记录）",
                    qualified_count=len(t1),
                    note=(
                        "该层对应「留在本段等白班」方案：不增加绕航程，但需等待本段班期；"
                        "吨级不足/不明的闸室仍被硬拦截。"
                    ),
                )
            )
            trace.append(f"route:relax:tier{tier_no}=target_name:qualified={len(t1)}")
            for it in t1:
                relaxed_members.append(
                    (it, (tier_no,), (RELAX_TARGET_NAME,), "zone_tonnage")
                )

        # Tier 2：松「航段范围」，纳入邻近航段（绕一程赶夜航的方案）
        tier_no += 1
        neighbor_pool = [it for it in tonnage_qualified if not _zone_ok(it)]
        steps.append(
            RelaxationStep(
                tier=tier_no,
                condition=RELAX_ZONE_SCOPE,
                condition_label="航段范围限定",
                relaxed_from=f"仅在航段「{effective_zone or '未指定'}」内检索",
                relaxed_to="放开到全部邻近航段（如淮扬航段等），允许绕航一个航段",
                reason="本段内仍无吨级合格且可放行的闸室，需通过邻近航段寻找替代通道",
                qualified_count=len(neighbor_pool),
                note=(
                    "该层对应「绕到邻近航段赶夜航」方案：增加绕航代价（默认每程 6h，可由 meta 覆盖），"
                    "但可利用邻近闸室夜航窗口缩短等待；吨级门槛依旧不放宽。"
                ),
            )
        )
        trace.append(f"route:relax:tier{tier_no}=zone:qualified={len(neighbor_pool)}")
        for it in neighbor_pool:
            kind = "reach_tonnage"
            if parsed.brt_terms and any(
                t and t in f"{it.lockway_title} {' '.join(it.brt_tags or ())}".lower()
                for t in parsed.brt_terms
            ):
                kind = "term_overlap"
            relaxed_members.append(
                (it, (tier_no,), (RELAX_TARGET_NAME if target_name else "", RELAX_ZONE_SCOPE)
                 if target_name else (RELAX_ZONE_SCOPE,),
                 kind)
            )

        # 合并去重（Tier1/Tier2 集合互斥：按航段区分），按双侧综合代价排序
        def _relax_sort_key(member: Tuple[LockNoticeCatalogItem, ...]) -> Tuple[float, float, str]:
            it = member[0]
            cost = build_route_cost(it, effective_zone, at, self._tz, self._leg_h, float(it.brt_base_score))
            return (cost.total_cost_h, -float(it.brt_base_score), it.lock_id)

        relaxed_members.sort(key=_relax_sort_key)
        entries = []
        for idx, (it, tiers, conds, kind) in enumerate(relaxed_members[:eff_limit], start=1):
            cost = build_route_cost(it, effective_zone, at, self._tz, self._leg_h, float(it.brt_base_score))
            cond_labels = "、".join(
                "闸名限定" if c == RELAX_TARGET_NAME else "航段限定" if c == RELAX_ZONE_SCOPE else c
                for c in conds if c
            )
            reason = (
                f"放宽「{cond_labels}」后入选：{cost.rationale}；"
                f"放宽候选按综合代价（绕航+等待）升序排列，当前第 {idx} 位，代价相同再比目录基础分。"
            )
            entries.append(
                _entry(
                    it,
                    phase="relaxed",
                    rank_index=idx,
                    tiers=tuple(t for t in tiers if t),
                    conds=tuple(c for c in conds if c),
                    match_kind=kind,
                    rank_reason=reason,
                )
            )

        if entries:
            ranking_rationale = self._relaxed_ranking_rationale(effective_zone, entries)
            summary = self._relaxation_summary(effective_zone, req_ton, steps, entries)
            answer = self._relaxed_answer(effective_zone, req_ton, steps, entries, ranking_rationale)
            outcome = ROUTE_RELAXED_OK
            phase = "relaxed"
            trace.append(f"route:decision=relaxed_ok:routes={len(entries)}")
        else:
            ranking_rationale = "所有放宽层级下均无满足「可见且额定吨级≥要求」的闸室，代价排序无候选可排。"
            summary = self._relaxation_summary(effective_zone, req_ton, steps, entries)
            answer = self._empty_answer(effective_zone, req_ton, items, cap_map, screening, verdict)
            outcome = ROUTE_NO_QUALIFIED_LOCK
            phase = "none"
            trace.append("route:decision=empty_qualified_list")

        return PassageRoutePlan(
            outcome_code=outcome,
            phase=phase,
            query_text=query_text,
            evaluated_at=at,
            zone=effective_zone,
            required_tonnage=req_ton,
            lexicon_generation=parsed.brt_lex_gen,
            verdict=verdict,
            query_spans=tuple(sp.serialize_brt_span() for sp in parsed.brt_spans),
            steps=tuple(steps),
            routes=tuple(entries),
            screening=tuple(screening),
            trace=tuple(trace),
            relaxation_summary=summary,
            ranking_rationale=ranking_rationale,
            answer=answer,
        )

    # ---- 文案生成 -----------------------------------------------------------

    def _direct_answer(
        self,
        zone: str,
        req_ton: Optional[int],
        entries: Sequence[PassageRouteEntry],
        verdict: Sequence[LexiconVerdict],
    ) -> str:
        zone_desc = zone or "全部航段"
        ton_desc = f"额定吨级≥{req_ton}吨" if req_ton is not None else "未指定吨级"
        names = "；".join(f"{e.lock_id} {e.lockway_title}（{e.river_reach}，额定{e.rated_tonnage}吨）" for e in entries)
        lex_desc = ""
        if verdict:
            v0 = verdict[0]
            lex_desc = (
                f"词典按优先级改判：原词「{v0.surface}」位置 [{v0.orig_start},{v0.orig_end}) "
                f"胜出为「{v0.chosen_canonical}」（{v0.chosen_rule_id}，优先级 {v0.chosen_priority}）。"
            )
        return (
            f"直达检索在{zone_desc}找到 {len(entries)} 个满足{ton_desc}且当前可放行的闸室，"
            f"按口径只列直达闸室：{names}。{lex_desc}"
        )

    def _relaxation_summary(
        self,
        zone: str,
        req_ton: Optional[int],
        steps: Sequence[RelaxationStep],
        entries: Sequence[PassageRouteEntry],
    ) -> str:
        parts = [f"要求 {req_ton} 吨船、航段「{zone or '未指定'}」直达无合格命中，启用分级放宽："]
        for s in steps:
            parts.append(
                f"第{s.tier}层松「{s.condition_label}」（{s.relaxed_from} → {s.relaxed_to}），"
                f"该层吨级合格 {s.qualified_count} 个。"
            )
        parts.append(f"放宽后最终可放行 {len(entries)} 个闸室；吨级门槛与封航拦截全程未放宽。")
        return " ".join(parts)

    def _relaxed_ranking_rationale(
        self, zone: str, entries: Sequence[PassageRouteEntry]
    ) -> str:
        same = [e for e in entries if not zone or e.river_reach == zone]
        neighbor = [e for e in entries if zone and e.river_reach != zone]
        bits = ["放宽候选统一按综合代价排序：综合代价 = 绕航代价（每多一程的航行/过闸成本）+ 到最近可用班期的等待代价。"]
        if same and neighbor:
            s = min(same, key=lambda e: e.cost.total_cost_h)
            n = min(neighbor, key=lambda e: e.cost.total_cost_h)
            bits.append(
                f"两边代价对比：本段方案 {s.lock_id}「{s.lockway_title}」绕航 {s.cost.detour_legs} 程"
                f"（{s.cost.detour_cost_h:.1f}h）+ 等待 {s.cost.wait_hours:.1f}h = {s.cost.total_cost_h:.1f}h；"
                f"邻近航段方案 {n.lock_id}「{n.lockway_title}」绕航 {n.cost.detour_legs} 程"
                f"（{n.cost.detour_cost_h:.1f}h）+ 等待 {n.cost.wait_hours:.1f}h = {n.cost.total_cost_h:.1f}h。"
            )
            winner = s if s.cost.total_cost_h <= n.cost.total_cost_h else n
            winner_reach = "本段方案" if winner is s else "邻近航段方案"
            bits.append(
                f"综合代价更低的是{winner_reach} {winner.lock_id}"
                f"（放宽候选排序第 {winner.rank_index} 位），因此排在首位；"
                f"若调度更看重少绕一程，可选择本段方案但需承担白班等待。"
            )
        else:
            top = entries[0]
            bits.append(f"首位 {top.lock_id} 综合代价 {top.cost.total_cost_h:.1f}h（{top.cost.rationale}）。")
        bits.append("代价相同时以目录基础分、lock_id 确定性兜底。")
        return " ".join(bits)

    def _relaxed_answer(
        self,
        zone: str,
        req_ton: Optional[int],
        steps: Sequence[RelaxationStep],
        entries: Sequence[PassageRouteEntry],
        rationale: str,
    ) -> str:
        head = f"直达无合格闸室，已按顺序放宽 {len(steps)} 项条件后找到 {len(entries)} 个可走闸室（{req_ton}吨门槛与封航拦截未放松）。"
        listing = "；".join(
            f"第{e.rank_index}位 {e.lock_id} {e.lockway_title}（{e.river_reach}，额定{e.rated_tonnage}吨，"
            f"绕程{e.cost.detour_legs}程/等待{e.cost.wait_hours:.1f}h/综合代价{e.cost.total_cost_h:.1f}h，"
            f"放宽条件：{'/'.join(e.relaxed_conditions) or '无'}）"
            for e in entries
        )
        return f"{head}排序结果：{listing}。排序理由见 ranking_rationale。"

    def _empty_answer(
        self,
        zone: str,
        req_ton: Optional[int],
        items: Sequence[LockNoticeCatalogItem],
        cap_map: Dict[str, RatedTonnage],
        screening: Sequence[RouteScreeningRow],
        verdict: Sequence[LexiconVerdict],
    ) -> str:
        zone_desc = zone or "全部航段"
        ton_blocked = [r for r in screening if REJ_TONNAGE_INSUFFICIENT in r.rejection_codes]
        unknown = [r for r in screening if REJ_TONNAGE_UNKNOWN in r.rejection_codes]
        closed = [r for r in screening if not r.visible]
        details = []
        if closed:
            details.append(
                "封航/窗口/授权拦截 "
                + "、".join(
                    f"{r.lock_id}（{r.visibility_reasons[0] if r.visibility_reasons else REJ_NOT_VISIBLE}）"
                    for r in closed
                )
            )
        if ton_blocked:
            details.append("额定吨级不足 " + "、".join(f"{r.lock_id}({r.rated_tonnage}t)" for r in ton_blocked))
        if unknown:
            details.append("额定吨级不明 " + "、".join(r.lock_id for r in unknown))
        lex_desc = ""
        if verdict:
            v0 = verdict[0]
            lex_desc = f"词典胜出闸名「{v0.chosen_canonical}」（原词「{v0.surface}」位置 [{v0.orig_start},{v0.orig_end})）在目录中也没有吨级合格的可放行闸室。"
        return (
            f"{req_ton} 吨船在{zone_desc}封航后的可走闸室清单为空："
            + ("；".join(details) if details else "目录中没有任何候选")
            + f"。{lex_desc}按口径返回空清单，额定吨级不足或不明的闸室一律未放行。"
        )
