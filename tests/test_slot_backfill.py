"""M8 空位补位纯函数引擎单元测试：同科优先、全局回退、原位保留与空槽审计。"""

from __future__ import annotations

import unittest

from seedpacket.slot_backfill.contracts import (
    SED_PICK_GLOBAL_RANK,
    SED_PICK_SAME_FAMILY,
    SED_SLOT_BACKFILLED,
    SED_SLOT_RETAINED,
    SED_SLOT_UNFILLED,
    SED_VACANCY_CATALOG_MISSING,
    SED_VACANCY_QUARANTINE,
    SED_VACANCY_WINDOW,
)
from seedpacket.slot_backfill.fill_engine import sed_backfill_slots, sed_resolve_vacancy_reason


class TestSeedBatchBackfillEngine(unittest.TestCase):
    def test_single_vacancy_prefers_same_family_even_if_ranked_far_behind(self) -> None:
        """空位只有一个时，同科候选即便适配排名远落后于别科候选也优先补位。"""
        # 原槽位 0 是禾本科 A（被禁播成空位），槽位 1 是豆科 B（保留）。
        original = ["A-MAIZE", "B-SOY"]
        original_family = {"A-MAIZE": "禾本科", "B-SOY": "豆科"}
        # 禁播项仍在名录（present），只是不在可见集合（visible）。
        present = {"A-MAIZE", "B-SOY", "X-SUN", "S-MAIZE2"}
        visible = {"B-SOY", "X-SUN", "S-MAIZE2"}
        block_reasons = {"A-MAIZE": "SEED_QUARANTINE_EMBARGO"}
        # 全局适配排名：菊科 X 第一，同科禾本科 S 排在其后。
        ranked = ["X-SUN", "S-MAIZE2", "B-SOY"]
        candidate_family = {"X-SUN": "菊科", "S-MAIZE2": "禾本科", "B-SOY": "豆科"}

        slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertEqual(retained, ["B-SOY"])
        self.assertEqual(backfilled, ["S-MAIZE2"])
        self.assertEqual(final, ["S-MAIZE2", "B-SOY"])
        slot0 = slots[0]
        self.assertEqual(slot0.sed_status, SED_SLOT_BACKFILLED)
        self.assertEqual(slot0.sed_filled_id, "S-MAIZE2")
        self.assertEqual(slot0.sed_pick_note, SED_PICK_SAME_FAMILY)
        self.assertEqual(slot0.sed_vacancy_reason, SED_VACANCY_QUARANTINE)

    def test_falls_back_to_global_rank_when_no_same_family_candidate(self) -> None:
        """同科无合规候选时，回退到全局适配排名最高的别科候选。"""
        original = ["A-MAIZE"]
        original_family = {"A-MAIZE": "禾本科"}
        present = {"A-MAIZE", "X-SUN", "Y-BEAN"}
        visible = {"X-SUN", "Y-BEAN"}
        block_reasons = {"A-MAIZE": "SED_OUTSIDE_EFFECTIVE_WINDOW"}
        ranked = ["X-SUN", "Y-BEAN"]
        candidate_family = {"X-SUN": "菊科", "Y-BEAN": "豆科"}

        slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertEqual(retained, [])
        self.assertEqual(backfilled, ["X-SUN"])
        self.assertEqual(final, ["X-SUN"])
        self.assertEqual(slots[0].sed_pick_note, SED_PICK_GLOBAL_RANK)
        self.assertEqual(slots[0].sed_vacancy_reason, SED_VACANCY_WINDOW)

    def test_retained_variety_keeps_original_position(self) -> None:
        """已领且仍可播品种保留原位，且不会被其它槽位重复使用。"""
        original = ["A-MAIZE", "B-SOY", "C-WHEAT"]
        original_family = {"A-MAIZE": "禾本科", "B-SOY": "豆科", "C-WHEAT": "禾本科"}
        present = {"A-MAIZE", "C-WHEAT", "S-MAIZE2", "X-SUN"}
        visible = {"A-MAIZE", "C-WHEAT", "S-MAIZE2", "X-SUN"}
        block_reasons = {"B-SOY": "SEED_QUARANTINE_EMBARGO"}
        ranked = ["S-MAIZE2", "X-SUN", "A-MAIZE", "C-WHEAT"]
        candidate_family = {"S-MAIZE2": "禾本科", "X-SUN": "菊科", "A-MAIZE": "禾本科", "C-WHEAT": "禾本科"}

        slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertEqual(slots[0].sed_status, SED_SLOT_RETAINED)
        self.assertEqual(slots[0].sed_original_id, "A-MAIZE")
        self.assertEqual(slots[2].sed_status, SED_SLOT_RETAINED)
        # 槽位 1 空位由豆科无候选 -> 全局排名第一的 S-MAIZE2 补进。
        self.assertEqual(slots[1].sed_status, SED_SLOT_BACKFILLED)
        self.assertEqual(slots[1].sed_filled_id, "S-MAIZE2")
        self.assertEqual(final, ["A-MAIZE", "S-MAIZE2", "C-WHEAT"])
        self.assertEqual(len(set(final)), len(final))

    def test_unfilled_when_no_eligible_candidate(self) -> None:
        """候选耗尽时空位标记未填补，最终名单缩短且审计轨迹保留。"""
        original = ["A-MAIZE", "B-SOY"]
        original_family = {"A-MAIZE": "禾本科", "B-SOY": "豆科"}
        present = {"A-MAIZE", "B-SOY"}
        visible = {"A-MAIZE"}
        block_reasons = {"B-SOY": "SEED_QUARANTINE_EMBARGO"}
        ranked = ["A-MAIZE"]
        candidate_family = {"A-MAIZE": "禾本科"}

        slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertEqual(retained, ["A-MAIZE"])
        self.assertEqual(backfilled, [])
        self.assertEqual(final, ["A-MAIZE"])
        self.assertEqual(slots[1].sed_status, SED_SLOT_UNFILLED)
        self.assertEqual(slots[1].sed_vacancy_reason, SED_VACANCY_QUARANTINE)

    def test_catalog_missing_vacancy_reason(self) -> None:
        """名录回退后已下架、当前目录缺失的品种识别为名录缺失型空位。"""
        self.assertEqual(
            sed_resolve_vacancy_reason("GONE", sed_present=set(), sed_block_reasons={}),
            SED_VACANCY_CATALOG_MISSING,
        )
        self.assertEqual(
            sed_resolve_vacancy_reason(
                "A-MAIZE", sed_present={"A-MAIZE"}, sed_block_reasons={"A-MAIZE": "SEED_QUARANTINE_EMBARGO"}
            ),
            SED_VACANCY_QUARANTINE,
        )
        self.assertEqual(
            sed_resolve_vacancy_reason(
                "A-MAIZE", sed_present={"A-MAIZE"}, sed_block_reasons={"A-MAIZE": "SED_OUTSIDE_EFFECTIVE_WINDOW"}
            ),
            SED_VACANCY_WINDOW,
        )

    def test_backfill_does_not_steal_retained_variety_from_later_slot(self) -> None:
        """前置空位不得补进后续槽位仍需原位保留的品种。"""
        # 槽位 2 的 A1 被禁播成空位；槽位 4 的 A2 同科且仍可播，必须保留原位、不被前移。
        original = ["B1", "M1", "A1", "C1", "A2"]
        original_family = {"B1": "豆科", "M1": "谷子科组", "A1": "禾本科", "C1": "菊科", "A2": "禾本科"}
        present = set(original) | {"S1"}
        visible = {"B1", "M1", "C1", "A2", "S1"}
        block_reasons = {"A1": "SEED_QUARANTINE_EMBARGO"}
        ranked = ["S1", "A2", "B1", "M1", "C1"]
        candidate_family = {
            "B1": "豆科", "M1": "谷子科组", "A1": "禾本科", "C1": "菊科", "A2": "禾本科", "S1": "禾本科"
        }

        slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertEqual(retained, ["B1", "M1", "C1", "A2"])
        # A1 空位由同科的 S1 补进，A2 留在槽位 4，绝不重复。
        self.assertEqual(backfilled, ["S1"])
        self.assertEqual(final, ["B1", "M1", "S1", "C1", "A2"])
        self.assertEqual(len(set(final)), len(final))

    def test_quarantine_blocked_never_enters_backfill_pool(self) -> None:
        """检疫禁播品种不在可见集合内，即使出现在召回排名也不会被补进。"""
        original = ["A-MAIZE"]
        original_family = {"A-MAIZE": "禾本科"}
        present = {"A-MAIZE", "Q-BLOCKED", "S-MAIZE2"}
        # Q-BLOCKED 被禁播，不在 visible。
        visible = {"S-MAIZE2"}
        block_reasons = {"A-MAIZE": "SEED_QUARANTINE_EMBARGO", "Q-BLOCKED": "SEED_QUARANTINE_EMBARGO"}
        ranked = ["Q-BLOCKED", "S-MAIZE2"]
        candidate_family = {"Q-BLOCKED": "禾本科", "S-MAIZE2": "禾本科"}

        _slots, retained, backfilled, final = sed_backfill_slots(
            original, original_family, visible, present, block_reasons, ranked, candidate_family
        )

        self.assertNotIn("Q-BLOCKED", final)
        self.assertEqual(backfilled, ["S-MAIZE2"])
        self.assertEqual(retained, [])


if __name__ == "__main__":
    unittest.main()
