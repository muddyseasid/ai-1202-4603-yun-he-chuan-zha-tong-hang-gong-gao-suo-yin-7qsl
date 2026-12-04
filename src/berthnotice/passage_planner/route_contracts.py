"""M6 封航后过闸路线检索契约：吨级门槛、直达/放宽阶梯、双侧代价排序与原词引用。

本模块只定义不可变数据结构与序列化，决策逻辑见 ``route_finder.py``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


# 决策状态码
ROUTE_DIRECT_OK = "ROUTE_DIRECT_OK"
ROUTE_RELAXED_OK = "ROUTE_RELAXED_OK"
ROUTE_NO_QUALIFIED_LOCK = "ROUTE_NO_QUALIFIED_LOCK"

# 放宽条件码（吨级与可见性是硬门槛，任何层级都不放宽）
RELAX_TARGET_NAME = "target_name"
RELAX_ZONE_SCOPE = "zone"

# 闸室筛除原因码
REJ_TONNAGE_UNKNOWN = "LCK_TONNAGE_UNKNOWN"
REJ_TONNAGE_INSUFFICIENT = "LCK_TONNAGE_INSUFFICIENT"
REJ_NOT_VISIBLE = "LCK_NOT_VISIBLE"
REJ_TARGET_NAME_MISMATCH = "LCK_TARGET_NAME_MISMATCH"


@dataclass(frozen=True)
class RatedTonnage:
    """闸室额定吨级解析结果；``tonnage is None`` 表示额定吨级不明。"""

    tonnage: int | None
    source: str
    evidence: Tuple[str, ...] = field(default_factory=tuple)

    def serialize(self) -> Dict[str, Any]:
        return {
            "rated_tonnage": self.tonnage,
            "capacity_source": self.source,
            "capacity_evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class LexiconVerdict:
    """单个原词（别名）经优先级改判后的胜出词条与原词位置。"""

    source_phrase: str
    surface: str
    orig_start: int
    orig_end: int
    chosen_rule_id: str
    chosen_canonical: str
    chosen_priority: int
    alternatives: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    overlap_re_adjudicated: bool = False

    def serialize(self) -> Dict[str, Any]:
        return {
            "source_phrase": self.source_phrase,
            "surface": self.surface,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "original_word": self.surface,
            "chosen_rule_id": self.chosen_rule_id,
            "winning_canonical": self.chosen_canonical,
            "chosen_priority": self.chosen_priority,
            "overlap_re_adjudicated": self.overlap_re_adjudicated,
            "candidates_by_priority": list(self.alternatives),
        }


@dataclass(frozen=True)
class RouteCitation:
    """召回命中所依据的原词位置引用（标出原词在查询中的字符区间）。"""

    surface: str
    orig_start: int
    orig_end: int
    rewritten: str
    rule_id: str = ""
    priority: int = 0
    role: str = "lock_alias"

    def serialize(self) -> Dict[str, Any]:
        return {
            "surface": self.surface,
            "original_word": self.surface,
            "orig_start": self.orig_start,
            "orig_end": self.orig_end,
            "rewritten": self.rewritten,
            "rule_id": self.rule_id,
            "priority": self.priority,
            "role": self.role,
        }


@dataclass(frozen=True)
class RouteCost:
    """绕航代价与等待代价的统一度量（小时），排序同时考虑两边。"""

    detour_legs: int
    detour_cost_h: float
    wait_kind: str
    wait_hours: float
    wait_detail: str
    quality_score: float
    total_cost_h: float
    rationale: str

    def serialize(self) -> Dict[str, Any]:
        return {
            "detour_legs": self.detour_legs,
            "detour_cost_h": round(self.detour_cost_h, 3),
            "wait_kind": self.wait_kind,
            "wait_hours": round(self.wait_hours, 3),
            "wait_detail": self.wait_detail,
            "quality_score": round(self.quality_score, 6),
            "total_cost_h": round(self.total_cost_h, 3),
            "cost_rationale": self.rationale,
        }


@dataclass(frozen=True)
class PassageRouteEntry:
    """一条可放行闸室路线（直达或放宽后入选）。"""

    lock_id: str
    lockway_title: str
    river_reach: str
    rated_tonnage: int | None
    capacity_source: str
    required_tonnage: int | None
    tonnage_margin_t: int | None
    phase: str  # "direct" | "relaxed"
    rank_index: int
    relaxation_tiers: Tuple[int, ...]
    relaxed_conditions: Tuple[str, ...]
    match_kind: str
    winning_canonical: str
    rule_id: str
    night_capable: bool
    day_capable: bool
    citations: Tuple[RouteCitation, ...]
    cost: RouteCost
    rank_reason: str
    decision_reason: str
    signal_value: float | None = None
    signal_source: str = ""

    def serialize(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "lock_id": self.lock_id,
            "title": self.lockway_title,
            "river_reach": self.river_reach,
            "rated_tonnage": self.rated_tonnage,
            "capacity_source": self.capacity_source,
            "required_tonnage": self.required_tonnage,
            "tonnage_margin_t": self.tonnage_margin_t,
            "phase": self.phase,
            "rank_index": self.rank_index,
            "relaxation_tiers": list(self.relaxation_tiers),
            "relaxed_conditions": list(self.relaxed_conditions),
            "match_kind": self.match_kind,
            "winning_lock_name": self.winning_canonical,
            "rule_id": self.rule_id,
            "night_capable": self.night_capable,
            "day_capable": self.day_capable,
            "citations": [c.serialize() for c in self.citations],
            "cost": self.cost.serialize(),
            "rank_reason": self.rank_reason,
            "decision_reason": self.decision_reason,
        }
        if self.signal_value is not None:
            out["signal"] = {
                "value": round(self.signal_value, 6),
                "unit": "m",
                "source": self.signal_source,
            }
        return out


@dataclass(frozen=True)
class RelaxationStep:
    """一次放宽动作：交代松了哪项条件、为什么松、放宽后合格数。"""

    tier: int
    condition: str
    condition_label: str
    relaxed_from: str
    relaxed_to: str
    reason: str
    qualified_count: int
    note: str

    def serialize(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "condition": self.condition,
            "condition_label": self.condition_label,
            "relaxed_from": self.relaxed_from,
            "relaxed_to": self.relaxed_to,
            "reason": self.reason,
            "qualified_count": self.qualified_count,
            "note": self.note,
        }


@dataclass(frozen=True)
class RouteScreeningRow:
    """全量闸室筛选台账（含被硬门槛拦下的原因，保证空清单可解释）。"""

    lock_id: str
    title: str
    river_reach: str
    rated_tonnage: int | None
    capacity_source: str
    visible: bool
    visibility_reasons: Tuple[str, ...]
    tonnage_pass: bool
    rejection_codes: Tuple[str, ...]
    rejection_detail: str = ""

    def serialize(self) -> Dict[str, Any]:
        return {
            "lock_id": self.lock_id,
            "title": self.title,
            "river_reach": self.river_reach,
            "rated_tonnage": self.rated_tonnage,
            "capacity_source": self.capacity_source,
            "visible": self.visible,
            "visibility_reasons": list(self.visibility_reasons),
            "tonnage_pass": self.tonnage_pass,
            "rejection_codes": list(self.rejection_codes),
            "rejection_detail": self.rejection_detail,
        }


@dataclass(frozen=True)
class PassageRoutePlan:
    """直达优先、分级放宽、双侧代价排序的完整路线检索结果。"""

    outcome_code: str
    phase: str  # "direct" | "relaxed" | "none"
    query_text: str
    evaluated_at: str
    zone: str
    required_tonnage: int | None
    lexicon_generation: int
    verdict: Tuple[LexiconVerdict, ...] = field(default_factory=tuple)
    query_spans: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    steps: Tuple[RelaxationStep, ...] = field(default_factory=tuple)
    routes: Tuple[PassageRouteEntry, ...] = field(default_factory=tuple)
    screening: Tuple[RouteScreeningRow, ...] = field(default_factory=tuple)
    trace: Tuple[str, ...] = field(default_factory=tuple)
    relaxation_summary: str = ""
    ranking_rationale: str = ""
    answer: str = ""

    def serialize(self) -> Dict[str, Any]:
        return {
            "outcome_code": self.outcome_code,
            "phase": self.phase,
            "query_text": self.query_text,
            "evaluated_at": self.evaluated_at,
            "zone": self.zone,
            "required_tonnage": self.required_tonnage,
            "lexicon_generation": self.lexicon_generation,
            "lexicon_verdict": [v.serialize() for v in self.verdict],
            "query_spans": list(self.query_spans),
            "relaxation_steps": [s.serialize() for s in self.steps],
            "routes": [e.serialize() for e in self.routes],
            # 与既有检索结果字段命名保持一致的别名视图
            "open_locks": [e.serialize() for e in self.routes],
            "screening": [r.serialize() for r in self.screening],
            "relaxation_summary": self.relaxation_summary,
            "ranking_rationale": self.ranking_rationale,
            "answer": self.answer,
            "trace": list(self.trace),
        }
