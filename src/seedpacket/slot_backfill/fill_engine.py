"""M8 空位补位纯函数引擎：在召回排序结果上执行同科优先的逐槽位补位。

引擎不直接访问数据库，全部输入以集合/序列/映射传入，保证同科优先与
确定性顺序可被单元测试精确覆盖。
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Set, Tuple

from seedpacket.slot_backfill.contracts import (
    SED_PICK_GLOBAL_RANK,
    SED_PICK_SAME_FAMILY,
    SED_SLOT_BACKFILLED,
    SED_SLOT_RETAINED,
    SED_SLOT_UNFILLED,
    SED_VACANCY_CATALOG_MISSING,
    SED_VACANCY_QUARANTINE,
    SED_VACANCY_WINDOW,
    SeedBatchBackfillSlot,
)

# 检疫/停权类拦截原因前缀与关键词，用于区分检疫禁播与播期窗失效。
SED_QUARANTINE_REASON_HINTS = ("QUARANTINE", "EMBARGO", "HOLD", "SUSPEND", "MASKED")


def sed_resolve_vacancy_reason(
    seed_id: str,
    sed_present: Set[str],
    sed_block_reasons: Dict[str, str],
) -> str:
    """判定某原槽位品种成为空位的根因：名录缺失、检疫禁播或播期窗失效。"""
    if seed_id not in sed_present:
        return SED_VACANCY_CATALOG_MISSING
    sed_reason = sed_block_reasons.get(seed_id, "")
    if sed_reason and any(h in sed_reason.upper() for h in SED_QUARANTINE_REASON_HINTS):
        return SED_VACANCY_QUARANTINE
    if sed_reason:
        return SED_VACANCY_WINDOW
    return SED_VACANCY_WINDOW


def sed_backfill_slots(
    sed_original_ids: Sequence[str],
    sed_original_family: Dict[str, str],
    sed_visible: Set[str],
    sed_present: Set[str],
    sed_block_reasons: Dict[str, str],
    sed_ranked_ids: Sequence[str],
    sed_candidate_family: Dict[str, str],
) -> Tuple[List[SeedBatchBackfillSlot], List[str], List[str], List[str]]:
    """按原回执槽位顺序执行补位。

    - 已领且仍可播（在当前名录且通过检疫/播期窗）的品种保留原位；
    - 空位先在合规召回候选中按同科属优先取第一名，无论其全局适配排名多靠后；
    - 同科无候选时回退到全局适配排名最高的合规候选；
    - 已用于保留或补位的品种不会再次占用其它槽位；
    - 候选耗尽时空位保留为未填补，由 slots 审计轨迹体现。
    """
    sed_used: Set[str] = set()
    sed_slots: List[SeedBatchBackfillSlot] = []
    sed_retained: List[str] = []
    sed_backfilled: List[str] = []
    sed_final: List[str] = []

    # 合规候选必须在当前可见集合内，且保留召回得到的确定性 RRF 排序。
    sed_eligible_ranked = [cid for cid in sed_ranked_ids if cid in sed_visible and cid in sed_present]

    # 先锁定全部"已领且仍可播"的保留品种，避免前面的空位补进后续槽位仍要保留的品种。
    sed_retainable = {sid for sid in sed_original_ids if sid in sed_present and sid in sed_visible}
    sed_used.update(sed_retainable)

    for sed_pos, sed_orig_id in enumerate(sed_original_ids):
        sed_orig_family = sed_original_family.get(sed_orig_id, "")
        if sed_orig_id in sed_retainable:
            sed_retained.append(sed_orig_id)
            sed_final.append(sed_orig_id)
            sed_slots.append(
                SeedBatchBackfillSlot(
                    sed_position=sed_pos,
                    sed_original_id=sed_orig_id,
                    sed_original_family=sed_orig_family,
                    sed_status=SED_SLOT_RETAINED,
                )
            )
            continue

        sed_reason = sed_resolve_vacancy_reason(sed_orig_id, sed_present, sed_block_reasons)
        sed_available = [cid for cid in sed_eligible_ranked if cid not in sed_used]
        sed_same_family = [
            cid
            for cid in sed_available
            if sed_orig_family and sed_candidate_family.get(cid, "") == sed_orig_family
        ]

        if sed_same_family:
            sed_pick = sed_same_family[0]
            sed_note = SED_PICK_SAME_FAMILY
        elif sed_available:
            sed_pick = sed_available[0]
            sed_note = SED_PICK_GLOBAL_RANK
        else:
            sed_slots.append(
                SeedBatchBackfillSlot(
                    sed_position=sed_pos,
                    sed_original_id=sed_orig_id,
                    sed_original_family=sed_orig_family,
                    sed_status=SED_SLOT_UNFILLED,
                    sed_vacancy_reason=sed_reason,
                )
            )
            continue

        sed_used.add(sed_pick)
        sed_backfilled.append(sed_pick)
        sed_final.append(sed_pick)
        sed_slots.append(
            SeedBatchBackfillSlot(
                sed_position=sed_pos,
                sed_original_id=sed_orig_id,
                sed_original_family=sed_orig_family,
                sed_status=SED_SLOT_BACKFILLED,
                sed_vacancy_reason=sed_reason,
                sed_filled_id=sed_pick,
                sed_filled_family=sed_candidate_family.get(sed_pick, ""),
                sed_pick_note=sed_note,
            )
        )

    return sed_slots, sed_retained, sed_backfilled, sed_final
