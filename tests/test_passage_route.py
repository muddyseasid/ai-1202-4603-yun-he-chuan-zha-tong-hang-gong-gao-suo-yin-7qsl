"""封航后过闸路线检索（M6 route_finder）验收测试。

覆盖任务口径：
- 三千吨/3000吨（含中文数字、全角）吨级解析；
- 额定吨级来自结构化 meta / 吨级声明 / 文本，不明或不足一律不放行；
- 词典重叠别称按优先级改判，召回用胜出闸名并标注原词位置；
- 先查直达，有合格命中只列直达；
- 直达为空分级放宽（闸名 → 航段），交代放宽条件；
- 放宽排序同时计入绕航代价与等待（白班/夜航）代价；
- 全部不合格返回空清单；CLI / HTTP / 管道集成可用。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Tuple

from berthnotice.cli import run_brt_cli
from berthnotice.db_store import CanalWalLedger
from berthnotice.http_app import create_brt_http_server
from berthnotice.pipeline import LockBulletinPipeline
from berthnotice.seed_loader import load_brt_baseline_seed
from berthnotice.canal_parser.contracts import LockNoticeParsedQuery, LockNoticeTokenSpan, LockNoticeTermRule
from berthnotice.draft_restriction.contracts import LockNoticeVisibilitySnapshot
from berthnotice.notice_staging.contracts import LockNoticeCatalogItem
from berthnotice.passage_planner.route_finder import (
    PassageRouteFinder,
    parse_tonnage_requirement,
    resolve_rated_tonnage,
)
from berthnotice.passage_planner.route_contracts import (
    ROUTE_DIRECT_OK,
    ROUTE_RELAXED_OK,
    ROUTE_NO_QUALIFIED_LOCK,
    REJ_TONNAGE_UNKNOWN,
    REJ_TONNAGE_INSUFFICIENT,
)


def make_item(
    lock_id: str,
    title: str,
    zone: str,
    tags: Tuple[str, ...] = (),
    meta: Dict[str, Any] | None = None,
    code: str | None = None,
    score: float = 0.8,
) -> LockNoticeCatalogItem:
    return LockNoticeCatalogItem(
        lock_id=lock_id,
        lockway_title=title,
        river_reach=zone,
        lockway_code=code or f"CODE-{lock_id}",
        brt_tags=tuple(tags),
        channel_depth_m=4.2,
        brt_base_score=score,
        lockway_exp_pos=1,
        lockway_is_new=False,
        brt_win_start="2026-01-01T00:00:00Z",
        brt_win_end="2027-06-01T00:00:00Z",
        brt_meta=dict(meta or {}),
    )


def make_visibility(visible_ids: Tuple[str, ...], blocked=()) -> LockNoticeVisibilitySnapshot:
    from berthnotice.draft_restriction.contracts import LockNoticeGateDecision

    return LockNoticeVisibilitySnapshot(
        brt_rest_gen=1,
        brt_visible_ids=tuple(visible_ids),
        brt_blocked=tuple(
            LockNoticeGateDecision(lock_id=b[0], brt_allowed=False, brt_block_reason=b[1])
            for b in blocked
        ),
        brt_all_masked=False,
        brt_mask_reason="",
    )


def target_parsed(
    query: str = "直达闸 3000吨",
    alias_surface: str = "直达闸",
    alias_start: int = 0,
    alias_end: int = 3,
    canonical: str = "封闭目标闸",
    rule_id: str = "T-1",
    ton_text: str = "3000吨",
    ton_start: int = 4,
    ton_end: int = 9,
) -> LockNoticeParsedQuery:
    alias_span = LockNoticeTokenSpan(
        brt_surface=alias_surface,
        brt_normalized=alias_surface,
        brt_orig_start=alias_start,
        brt_orig_end=alias_end,
        brt_rewritten=canonical,
        brt_rule_id=rule_id,
    )
    ton_span = LockNoticeTokenSpan(
        brt_surface=ton_text,
        brt_normalized=ton_text,
        brt_orig_start=ton_start,
        brt_orig_end=ton_end,
        brt_rewritten=ton_text,
        brt_rule_id="",
    )
    return LockNoticeParsedQuery(
        lockway_query=query,
        brt_norm_query=query,
        brt_rewritten_query=f"{canonical} {ton_text}",
        brt_lex_gen=1,
        brt_spans=(alias_span, ton_span),
        brt_terms=(canonical, ton_text, alias_surface),
    )


TARGET_RULE = LockNoticeTermRule(
    brt_rule_id="T-1",
    brt_alias_src="直达闸",
    brt_canon_dst="封闭目标闸",
    brt_rule_prio=10,
    brt_equiv_grp="target-grp",
    brt_eff_start="2026-01-01T00:00:00Z",
    brt_eff_end="2027-01-01T00:00:00Z",
)


class TestTonnageParsing(unittest.TestCase):
    def test_query_tonnage_arabic_chinese_and_fullwidth(self) -> None:
        self.assertEqual(parse_tonnage_requirement("苏北干线 三千吨船 封航"), 3000)
        self.assertEqual(parse_tonnage_requirement("三线深水闸 3000吨"), 3000)
        self.assertEqual(parse_tonnage_requirement("３０００吨"), 3000)
        self.assertEqual(parse_tonnage_requirement("2千吨级船"), 2000)
        self.assertEqual(parse_tonnage_requirement("一千五百吨"), 1500)
        self.assertIsNone(parse_tonnage_requirement("极地破冰船北极航线"))
        self.assertIsNone(parse_tonnage_requirement(""))

    def test_rated_tonnage_sources_and_unknown(self) -> None:
        meta_item = make_item("M1", "某闸", "苏北干线", meta={"rated_tonnage": 3000})
        rated = resolve_rated_tonnage(meta_item)
        self.assertEqual(rated.tonnage, 3000)
        self.assertEqual(rated.source, "extra_meta")

        title_item = make_item("M2", "二号枢纽夜间连续放行闸室 2000吨级", "苏北干线",
                               tags=("夜间连续放行闸室", "2000吨"))
        rated = resolve_rated_tonnage(title_item)
        self.assertEqual(rated.tonnage, 2000)
        self.assertEqual(rated.source, "rating_pattern")

        tag_item = make_item("M3", "高邮湖支线节水船闸", "淮扬航段",
                             tags=("节水船闸", "1500吨", "夜间连续放行闸室"))
        rated = resolve_rated_tonnage(tag_item)
        self.assertEqual(rated.tonnage, 1500)
        self.assertEqual(rated.source, "text_pattern")

        unknown_item = make_item("M4", "无名闸室", "苏北干线", tags=("通航",))
        rated = resolve_rated_tonnage(unknown_item)
        self.assertIsNone(rated.tonnage)
        self.assertEqual(rated.source, "unknown")


class TestRouteFinderDecisionFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.finder = PassageRouteFinder()

    def test_direct_qualified_lists_only_direct(self) -> None:
        target_rule = LockNoticeTermRule(
            brt_rule_id="T-1", brt_alias_src="直达闸", brt_canon_dst="直达目标闸",
            brt_rule_prio=10, brt_equiv_grp="target-grp",
            brt_eff_start="2026-01-01T00:00:00Z", brt_eff_end="2027-01-01T00:00:00Z",
        )
        target = make_item(
            "T1", "直达目标闸 3000吨级通航", "苏北干线",
            tags=("直达目标闸", "3000吨", "深水"), score=0.95,
        )
        same_zone_alt = make_item(
            "ALT-Z", "本段其他闸 3000吨级", "苏北干线", tags=("本段其他闸", "3000吨"), score=0.7,
        )
        neighbor = make_item(
            "N1", "邻段夜航闸 3000吨级", "淮扬航段",
            tags=("邻段夜航闸", "3000吨", "夜航"),
            meta={"rated_tonnage": 3000, "detour_legs": 1, "wait_hours": 2.0},
        )
        items = [target, same_zone_alt, neighbor]
        vis = make_visibility(("T1", "ALT-Z", "N1"))
        parsed = target_parsed(canonical="直达目标闸")
        plan = self.finder.plan_passage_route(
            query_text="直达闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
            parsed=parsed, rules=(target_rule,), items=items, visibility=vis,
        )
        self.assertEqual(plan.outcome_code, ROUTE_DIRECT_OK)
        self.assertEqual(plan.phase, "direct")
        self.assertEqual([r.lock_id for r in plan.routes], ["T1"])
        self.assertEqual(plan.steps, ())
        self.assertTrue(all(r.phase == "direct" for r in plan.routes))
        # 胜出闸名与原词位置被带回
        entry = plan.routes[0]
        self.assertEqual(entry.match_kind, "winning_name")
        self.assertEqual(entry.winning_canonical, "直达目标闸")
        alias_cite = [c for c in entry.citations if c.role == "lock_alias"][0]
        self.assertEqual((alias_cite.orig_start, alias_cite.orig_end), (0, 3))
        self.assertEqual(alias_cite.surface, "直达闸")
        self.assertEqual(plan.verdict[0].chosen_rule_id, "T-1")
        self.assertEqual(plan.verdict[0].chosen_canonical, "直达目标闸")

    def test_relax_ladder_and_cost_tradeoff_ranking(self) -> None:
        day_lock = make_item(
            "D-DAY", "本段白班船闸 3000吨级", "苏北干线",
            tags=("本段白班船闸", "3000吨", "白班"),
            meta={"rated_tonnage": 3000, "wait_hours": 14.0, "wait_detail": "等下一白班"},
            score=0.88,
        )
        night_lock = make_item(
            "N-NIGHT", "邻段夜航船闸 3000吨级", "淮扬航段",
            tags=("邻段夜航船闸", "3000吨", "夜航"),
            meta={"rated_tonnage": 3000, "detour_legs": 1, "detour_cost_h": 6.0,
                  "wait_hours": 2.0, "wait_detail": "赶下一夜航窗口"},
            score=0.82,
        )
        low = make_item("LOW-2000", "本段二线闸 2000吨级", "苏北干线",
                        tags=("本段二线闸", "2000吨"))
        unknown = make_item("UNK-X", "邻段无名闸室", "淮扬航段", tags=("通航",))
        items = [day_lock, night_lock, low, unknown]
        vis = make_visibility(("D-DAY", "N-NIGHT", "LOW-2000", "UNK-X"))
        plan = self.finder.plan_passage_route(
            query_text="直达闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
            parsed=target_parsed(), rules=(TARGET_RULE,), items=items, visibility=vis,
        )
        self.assertEqual(plan.outcome_code, ROUTE_RELAXED_OK)
        self.assertEqual(plan.phase, "relaxed")
        # 综合代价：邻段夜航 6+2=8h 先于本段白班 0+14=14h
        self.assertEqual([r.lock_id for r in plan.routes], ["N-NIGHT", "D-DAY"])
        by_id = {r.lock_id: r for r in plan.routes}
        self.assertAlmostEqual(by_id["N-NIGHT"].cost.total_cost_h, 8.0, places=3)
        self.assertAlmostEqual(by_id["D-DAY"].cost.total_cost_h, 14.0, places=3)
        self.assertEqual(by_id["N-NIGHT"].relaxed_conditions, ("target_name", "zone"))
        self.assertEqual(by_id["D-DAY"].relaxed_conditions, ("target_name",))
        self.assertEqual([(s.condition, s.qualified_count) for s in plan.steps],
                         [("target_name", 1), ("zone", 1)])
        # 放宽说明交代了松掉的条件与排序理由（两边代价）
        self.assertIn("闸名直达限定", plan.relaxation_summary)
        self.assertIn("航段范围限定", plan.relaxation_summary)
        self.assertIn("14.0", plan.ranking_rationale)
        self.assertIn("8.0", plan.ranking_rationale)
        self.assertIn("综合代价", plan.ranking_rationale)
        # 吨级不足/不明者绝不出现在路线中
        self.assertNotIn("LOW-2000", {r.lock_id for r in plan.routes})
        self.assertNotIn("UNK-X", {r.lock_id for r in plan.routes})
        screen = {r.lock_id: r for r in plan.screening}
        self.assertIn(REJ_TONNAGE_INSUFFICIENT, screen["LOW-2000"].rejection_codes)
        self.assertIn(REJ_TONNAGE_UNKNOWN, screen["UNK-X"].rejection_codes)

    def test_stay_option_wins_when_day_shift_open(self) -> None:
        day_lock = make_item(
            "D-DAY", "本段白班船闸 3000吨级", "苏北干线",
            tags=("本段白班船闸", "3000吨", "白班"), score=0.9,
        )
        night_lock = make_item(
            "N-NIGHT", "邻段夜航船闸 3000吨级", "淮扬航段",
            tags=("邻段夜航船闸", "3000吨", "夜航"),
            meta={"rated_tonnage": 3000, "detour_legs": 1, "detour_cost_h": 6.0,
                  "wait_hours": 2.0},
        )
        items = [day_lock, night_lock]
        vis = make_visibility(("D-DAY", "N-NIGHT"))
        # 2026-12-02T02:00Z = 北京 10:00，白班窗口进行中，本段方案等待为 0
        plan = self.finder.plan_passage_route(
            query_text="直达闸 3000吨", at="2026-12-02T02:00:00Z", zone="苏北干线",
            parsed=target_parsed(), rules=(TARGET_RULE,), items=items, visibility=vis,
        )
        self.assertEqual(plan.outcome_code, ROUTE_RELAXED_OK)
        self.assertEqual([r.lock_id for r in plan.routes], ["D-DAY", "N-NIGHT"])
        self.assertAlmostEqual(plan.routes[0].cost.total_cost_h, 0.0, places=3)
        self.assertEqual(plan.routes[0].cost.wait_kind, "day_shift_open")

    def test_all_unqualified_returns_empty_list(self) -> None:
        low = make_item("LOW-2000", "某闸 2000吨级", "苏北干线", tags=("某闸", "2000吨"))
        unknown = make_item("UNK", "某闸室", "苏北干线", tags=("通航",))
        closed = make_item("CLOSED-3000", "三号目标闸 3000吨", "苏北干线",
                           tags=("三号目标闸", "3000吨"))
        items = [low, unknown, closed]
        vis = make_visibility(("LOW-2000", "UNK"),
                              blocked=(("CLOSED-3000", "GATE_MAINTENANCE_CLOSURE"),))
        parsed = LockNoticeParsedQuery(
            lockway_query="苏北干线 3000吨",
            brt_norm_query="苏北干线 3000吨",
            brt_rewritten_query="苏北干线 3000吨",
            brt_lex_gen=1,
            brt_spans=(
                LockNoticeTokenSpan("苏北干线", "苏北干线", 0, 4, "苏北干线", ""),
                LockNoticeTokenSpan("3000吨", "3000吨", 5, 10, "3000吨", ""),
            ),
            brt_terms=("苏北干线", "3000吨"),
        )
        plan = self.finder.plan_passage_route(
            query_text="苏北干线 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
            parsed=parsed, rules=(), items=items, visibility=vis,
        )
        self.assertEqual(plan.outcome_code, ROUTE_NO_QUALIFIED_LOCK)
        self.assertEqual(plan.phase, "none")
        self.assertEqual(plan.routes, ())
        data = plan.serialize()
        self.assertEqual(data["routes"], [])
        self.assertEqual(data["open_locks"], [])
        self.assertTrue(plan.answer)
        self.assertIn("GATE_MAINTENANCE_CLOSURE", plan.answer)
        screen_ids = {r.lock_id: r.rejection_codes for r in plan.screening}
        self.assertIn(REJ_TONNAGE_INSUFFICIENT, screen_ids["LOW-2000"])
        self.assertIn(REJ_TONNAGE_UNKNOWN, screen_ids["UNK"])
        self.assertIn("LCK_NOT_VISIBLE", screen_ids["CLOSED-3000"])

    def test_tonnage_gate_never_relaxed_in_neighbor_tier(self) -> None:
        # 本段无合格；邻近只有 1500t 与不明吨级，放宽航段后仍必须空清单
        low_neighbor = make_item("N-1500", "邻段节水闸 1500吨级", "淮扬航段",
                                 tags=("节水船闸", "1500吨"))
        unknown_neighbor = make_item("N-UNK", "邻段新闸", "淮扬航段", tags=("通航",))
        items = [low_neighbor, unknown_neighbor]
        vis = make_visibility(("N-1500", "N-UNK"))
        plan = self.finder.plan_passage_route(
            query_text="直达闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
            parsed=target_parsed(), rules=(TARGET_RULE,), items=items, visibility=vis,
        )
        self.assertEqual(plan.outcome_code, ROUTE_NO_QUALIFIED_LOCK)
        self.assertEqual(plan.routes, ())
        self.assertEqual([s.condition for s in plan.steps], ["target_name", "zone"])


class TestRoutePipelineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "route.sqlite3"
        self.store = CanalWalLedger(self.db_path)
        load_brt_baseline_seed(self.store.connection)
        self.pipe = LockBulletinPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_literal_scenario_returns_only_direct_lck301(self) -> None:
        plan = self.pipe.plan_passage_route(
            "苏北干线的三千吨船找封航后的可走闸室",
            at="2026-12-02T10:00:00Z",
        )
        self.assertEqual(plan["outcome_code"], ROUTE_DIRECT_OK)
        self.assertEqual(plan["required_tonnage"], 3000)
        self.assertEqual(plan["zone"], "苏北干线")
        self.assertEqual([r["lock_id"] for r in plan["routes"]], ["LCK-301"])
        self.assertEqual(plan["routes"][0]["rated_tonnage"], 3000)
        # 2000/1500 吨闸室被吨级门槛拦下
        rejected = {s["lock_id"]: s["rejection_codes"] for s in plan["screening"]}
        self.assertIn(REJ_TONNAGE_INSUFFICIENT, rejected["LCK-302"])
        self.assertIn(REJ_TONNAGE_INSUFFICIENT, rejected["LCK-303"])
        self.assertIn(REJ_TONNAGE_INSUFFICIENT, rejected["LCK-305"])
        self.assertIn("LCK_NOT_VISIBLE", rejected["LCK-304"])

    def test_alias_uses_winning_name_and_marks_positions(self) -> None:
        plan = self.pipe.plan_passage_route(
            "三线深水闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
        )
        self.assertEqual(plan["outcome_code"], ROUTE_DIRECT_OK)
        verdict = plan["lexicon_verdict"][0]
        self.assertEqual(verdict["chosen_rule_id"], "C-01")
        self.assertEqual(verdict["winning_canonical"], "三号复线深水船闸")
        self.assertEqual(verdict["chosen_priority"], 22)
        self.assertTrue(verdict["overlap_re_adjudicated"])
        self.assertEqual((verdict["orig_start"], verdict["orig_end"]), (0, 5))
        route = plan["routes"][0]
        self.assertEqual(route["lock_id"], "LCK-301")
        self.assertEqual(route["match_kind"], "winning_name")
        alias_cite = [c for c in route["citations"] if c["role"] == "lock_alias"][0]
        self.assertEqual((alias_cite["orig_start"], alias_cite["orig_end"]), (0, 5))
        self.assertEqual(alias_cite["rule_id"], "C-01")

    def test_lexicon_update_flips_priority_and_triggers_relax(self) -> None:
        self.pipe.upsert_brt_lexicon_rule(
            {
                "rule_id": "C-02",
                "source": "三线深水闸",
                "canonical": "老一号浅水闸",
                "priority": 30,
                "equiv_group": "lock-1",
                "eff_start": "2026-01-01T00:00:00Z",
                "eff_end": "2027-01-01T00:00:00Z",
            },
            "2026-12-02T10:30:00Z",
        )
        plan = self.pipe.plan_passage_route(
            "三线深水闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
        )
        self.assertEqual(plan["outcome_code"], ROUTE_RELAXED_OK)
        verdict = plan["lexicon_verdict"][0]
        self.assertEqual(verdict["chosen_rule_id"], "C-02")
        self.assertEqual(verdict["winning_canonical"], "老一号浅水闸")
        self.assertEqual([s["condition"] for s in plan["relaxation_steps"]],
                         ["target_name", "zone"])
        # 胜出闸名在目录无同名记录 → 松闸名后本段唯一吨级合格者 LCK-301 入选
        self.assertEqual([r["lock_id"] for r in plan["routes"]], ["LCK-301"])
        self.assertEqual(plan["routes"][0]["relaxed_conditions"], ["target_name"])
        self.assertIn("闸名直达限定", plan["relaxation_summary"])
        self.assertIn("航段范围限定", plan["relaxation_summary"])

    def test_execute_query_embeds_passage_route_without_breaking_classic(self) -> None:
        result = self.pipe.execute_brt_query(
            "三线深水闸 3000吨", at="2026-12-02T10:00:00Z", zone="苏北干线",
        )
        self.assertIn("passage_route", result)
        route = result["passage_route"]
        self.assertEqual(route["routes"][0]["lock_id"], "LCK-301")
        # 经典检索主列表同样执行吨级硬门槛：2000 吨的 LCK-302 不得放行
        self.assertEqual([e["lock_id"] for e in result["open_locks"]], ["LCK-301"])
        # 回执与放行结果绑定同一闸室
        self.assertEqual(list(result["receipt"]["item_ids"]), ["LCK-301"])
        self.assertTrue(result["receipt"]["receipt_id"])

    def test_cli_find_route_command(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_route.sqlite3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_brt_cli(
                ["--db", cli_db, "find-route",
                 "--query", "三线深水闸 3000吨",
                 "--at", "2026-12-02T10:00:00Z", "--zone", "苏北干线"]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["outcome_code"], ROUTE_DIRECT_OK)
        self.assertEqual(payload["routes"][0]["lock_id"], "LCK-301")

    def test_http_passage_route_endpoint(self) -> None:
        server = create_brt_http_server("127.0.0.1", 0, self.pipe)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/api/v1/passage/route"
            body = json.dumps({
                "query": "苏北干线的三千吨船找封航后的可走闸室",
                "at": "2026-12-02T10:00:00Z",
            }).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["outcome_code"], ROUTE_DIRECT_OK)
            self.assertEqual([r["lock_id"] for r in payload["routes"]], ["LCK-301"])

            get_query = urllib.parse.urlencode({"query": "三线深水闸 3000吨", "zone": "苏北干线"})
            get_url = f"{url}?{get_query}"
            with urllib.request.urlopen(get_url, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                get_payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(get_payload["routes"][0]["lock_id"], "LCK-301")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
