"""M8 试种回执空位补位数据契约：描述逐槽位补位决策与补位回执。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


# 已领且仍可播的品种保留在原槽位。
SED_SLOT_RETAINED = "SED_SLOT_RETAINED"
# 空位已由召回候选补进。
SED_SLOT_BACKFILLED = "SED_SLOT_BACKFILLED"
# 空位存在但已无合规候选可补，槽位空缺。
SED_SLOT_UNFILLED = "SED_SLOT_UNFILLED"

# 空位产生原因码。
SED_VACANCY_QUARANTINE = "SED_VACANCY_QUARANTINE_BLOCKED"
SED_VACANCY_WINDOW = "SED_VACANCY_OUTSIDE_WINDOW"
SED_VACANCY_CATALOG_MISSING = "SED_VACANCY_CATALOG_MISSING"

# 补位选择说明。
SED_PICK_SAME_FAMILY = "SED_PICK_SAME_FAMILY_PRIORITY"
SED_PICK_GLOBAL_RANK = "SED_PICK_GLOBAL_RANK_FALLBACK"


@dataclass(frozen=True)
class SeedBatchBackfillSlot:
    """描述原试种回执某一槽位在补位后的处置结果。"""

    sed_position: int
    sed_original_id: str
    sed_original_family: str
    sed_status: str
    sed_vacancy_reason: str = ""
    sed_filled_id: str = ""
    sed_filled_family: str = ""
    sed_pick_note: str = ""

    def serialize_sed_slot(self) -> Dict[str, Any]:
        return {
            "position": self.sed_position,
            "original_seed_id": self.sed_original_id,
            "original_crop_family": self.sed_original_family,
            "status": self.sed_status,
            "vacancy_reason": self.sed_vacancy_reason,
            "filled_seed_id": self.sed_filled_id,
            "filled_crop_family": self.sed_filled_family,
            "selection_note": self.sed_pick_note,
        }


@dataclass(frozen=True)
class SeedBatchBackfillReceipt:
    """按原试种回执补位后签发的新补位回执（绑定名录与检疫两维世代）。"""

    sed_backfill_id: str
    sed_source_receipt_id: str
    sed_issued_at: str
    sed_query_text: str
    sed_cat_gen: int
    sed_rest_gen: int
    sed_original_ids: Tuple[str, ...]
    sed_retained_ids: Tuple[str, ...]
    sed_backfilled_ids: Tuple[str, ...]
    sed_final_ids: Tuple[str, ...]
    sed_slots: Tuple[SeedBatchBackfillSlot, ...] = field(default_factory=tuple)
    sed_reused: bool = False

    def serialize_sed_backfill(self) -> Dict[str, Any]:
        return {
            "backfill_id": self.sed_backfill_id,
            "source_receipt_id": self.sed_source_receipt_id,
            "issued_at": self.sed_issued_at,
            "query_text": self.sed_query_text,
            "catalog_generation": self.sed_cat_gen,
            "restriction_generation": self.sed_rest_gen,
            "reused": self.sed_reused,
            "original_item_ids": list(self.sed_original_ids),
            "retained_item_ids": list(self.sed_retained_ids),
            "backfilled_item_ids": list(self.sed_backfilled_ids),
            "final_item_ids": list(self.sed_final_ids),
            "slots": [s.serialize_sed_slot() for s in self.sed_slots],
        }
