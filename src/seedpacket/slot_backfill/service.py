"""M8 试种回执空位补位编排服务：串联解析、检疫拦截、召回与同科优先补位。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from seedpacket.crop_normalizer.service import SeedBatchLexiconService
from seedpacket.variety_books.service import SeedBatchCatalogService
from seedpacket.quarantine_rules.service import SeedBatchRestrictionService
from seedpacket.plot_recall.service import SeedBatchRecallService
from seedpacket.trial_manifest.service import SeedBatchAuditService
from seedpacket.slot_backfill.contracts import SeedBatchBackfillReceipt, SeedBatchBackfillSlot
from seedpacket.slot_backfill.fill_engine import sed_backfill_slots


class SeedBatchBackfillNotFoundError(RuntimeError):
    """原试种回执不存在，无法据此补位。"""


def sed_build_backfill_id(sed_source_receipt_id: str, sed_cat_gen: int, sed_rest_gen: int) -> str:
    """基于源回执与名录/检疫两维世代生成确定性补位回执编号（重试保持稳定）。"""
    sed_seed = f"{sed_source_receipt_id}|cat={sed_cat_gen}|rest={sed_rest_gen}|BFL"
    return "BFL-" + hashlib.sha256(sed_seed.encode("utf-8")).hexdigest()[:12].upper()


class SeedBatchBackfillService:
    def __init__(
        self,
        sed_conn: sqlite3.Connection,
        sed_lexicon: SeedBatchLexiconService,
        sed_catalog: SeedBatchCatalogService,
        sed_restriction: SeedBatchRestrictionService,
        sed_recall: SeedBatchRecallService,
        sed_audit: SeedBatchAuditService,
    ) -> None:
        self._sed_conn = sed_conn
        self.sed_lexicon = sed_lexicon
        self.sed_catalog = sed_catalog
        self.sed_restriction = sed_restriction
        self.sed_recall = sed_recall
        self.sed_audit = sed_audit

    def load_sed_backfill(self, sed_backfill_id: str) -> Optional[SeedBatchBackfillReceipt]:
        sed_row = self._sed_conn.execute(
            "SELECT sed_backfill_id, sed_source_receipt_id, sed_issued_at, sed_query_text, sed_cat_generation, "
            "sed_rest_generation, sed_original_ids_json, sed_retained_ids_json, sed_backfilled_ids_json, "
            "sed_final_ids_json, sed_slots_json FROM sed_backfill_receipts WHERE sed_backfill_id = ?",
            (sed_backfill_id,),
        ).fetchone()
        if sed_row is None:
            return None
        return self._sed_row_to_receipt(sed_row)

    def list_sed_backfills_for_receipt(self, sed_source_receipt_id: str) -> List[SeedBatchBackfillReceipt]:
        sed_rows = self._sed_conn.execute(
            "SELECT sed_backfill_id, sed_source_receipt_id, sed_issued_at, sed_query_text, sed_cat_generation, "
            "sed_rest_generation, sed_original_ids_json, sed_retained_ids_json, sed_backfilled_ids_json, "
            "sed_final_ids_json, sed_slots_json FROM sed_backfill_receipts "
            "WHERE sed_source_receipt_id = ? ORDER BY sed_cat_generation, sed_rest_generation",
            (sed_source_receipt_id,),
        ).fetchall()
        return [self._sed_row_to_receipt(r) for r in sed_rows]

    def _sed_row_to_receipt(self, sed_row: Sequence[Any]) -> SeedBatchBackfillReceipt:
        sed_slots_raw = json.loads(sed_row[10])
        return SeedBatchBackfillReceipt(
            sed_backfill_id=sed_row[0],
            sed_source_receipt_id=sed_row[1],
            sed_issued_at=sed_row[2],
            sed_query_text=sed_row[3],
            sed_cat_gen=int(sed_row[4]),
            sed_rest_gen=int(sed_row[5]),
            sed_original_ids=tuple(json.loads(sed_row[6])),
            sed_retained_ids=tuple(json.loads(sed_row[7])),
            sed_backfilled_ids=tuple(json.loads(sed_row[8])),
            sed_final_ids=tuple(json.loads(sed_row[9])),
            sed_slots=tuple(SeedBatchBackfillSlot(**s) for s in sed_slots_raw),
            sed_reused=True,
        )

    def backfill_sed_receipt(
        self,
        sed_source_receipt_id: str,
        sed_at: str,
        sed_zone: str = "",
        sed_user_id: Optional[str] = None,
    ) -> SeedBatchBackfillReceipt:
        # 1. 载入原试种回执；不存在直接拒绝。
        sed_source = self.sed_audit.load_sed_receipt(sed_source_receipt_id)
        if sed_source is None:
            raise SeedBatchBackfillNotFoundError(f"SED_SOURCE_RECEIPT_NOT_FOUND:{sed_source_receipt_id}")

        sed_cat_gen = self.sed_catalog.current_sed_cat_gen()
        sed_rest_gen = self.sed_restriction.current_sed_rest_gen()
        sed_backfill_id = sed_build_backfill_id(sed_source_receipt_id, sed_cat_gen, sed_rest_gen)

        # 2. 名录与检疫世代均未变时，重试直接回读已签发补位回执，不新增。
        sed_existing = self.load_sed_backfill(sed_backfill_id)
        if sed_existing is not None:
            return sed_existing

        # 3. 现行检疫/播期窗在补位召回前拦截：可见性先于召回计算。
        sed_items = self.sed_catalog.list_sed_items()
        sed_present = {it.seed_id for it in sed_items}
        sed_visibility = self.sed_restriction.evaluate_sed_items(sed_items, sed_at, sed_user_id)
        sed_visible = set(sed_visibility.sed_visible_ids)
        sed_block_reasons = {d.seed_id: d.sed_block_reason for d in sed_visibility.sed_blocked}

        # 4. 用原查询重新走词典解析与双路召回，得到当前合规候选的确定性适配排名。
        sed_parsed = self.sed_lexicon.parse_sed_request(sed_source.sed_query_text, sed_at)
        sed_recall = self.sed_recall.retrieve_sed_candidates(sed_parsed, sed_items, sed_visibility, sed_zone)
        sed_ranked_ids = [h.seed_id for h in sed_recall.sed_hits]

        # 5. 回溯原品种科属：优先当前名录，缺失则从绑定目录世代及更早快照聚合。
        sed_original_family = {it.seed_id: it.crop_family for it in sed_items}
        sed_hist_family = self.sed_catalog.load_sed_historical_family_map(sed_source.sed_editions.sed_cat_g)
        for sed_iid, sed_fam in sed_hist_family.items():
            sed_original_family.setdefault(sed_iid, sed_fam)

        sed_candidate_family = {it.seed_id: it.crop_family for it in sed_items}

        # 6. 同科优先的逐槽位补位（检疫禁播项已不在 visible，天然不会被召回补进）。
        sed_slots, sed_retained, sed_backfilled, sed_final = sed_backfill_slots(
            sed_original_ids=sed_source.sed_item_ids,
            sed_original_family=sed_original_family,
            sed_visible=sed_visible,
            sed_present=sed_present,
            sed_block_reasons=sed_block_reasons,
            sed_ranked_ids=sed_ranked_ids,
            sed_candidate_family=sed_candidate_family,
        )

        sed_receipt = SeedBatchBackfillReceipt(
            sed_backfill_id=sed_backfill_id,
            sed_source_receipt_id=sed_source_receipt_id,
            sed_issued_at=sed_at,
            sed_query_text=sed_source.sed_query_text,
            sed_cat_gen=sed_cat_gen,
            sed_rest_gen=sed_rest_gen,
            sed_original_ids=tuple(sed_source.sed_item_ids),
            sed_retained_ids=tuple(sed_retained),
            sed_backfilled_ids=tuple(sed_backfilled),
            sed_final_ids=tuple(sed_final),
            sed_slots=tuple(sed_slots),
            sed_reused=False,
        )
        self._persist_sed_backfill(sed_receipt)
        return sed_receipt

    def _persist_sed_backfill(self, sed_receipt: SeedBatchBackfillReceipt) -> None:
        sed_slots_json = [self._sed_slot_to_dict(s) for s in sed_receipt.sed_slots]
        with self._sed_conn:
            self._sed_conn.execute(
                "INSERT INTO sed_backfill_receipts "
                "(sed_backfill_id, sed_source_receipt_id, sed_issued_at, sed_query_text, sed_cat_generation, "
                "sed_rest_generation, sed_original_ids_json, sed_retained_ids_json, sed_backfilled_ids_json, "
                "sed_final_ids_json, sed_slots_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sed_receipt.sed_backfill_id,
                    sed_receipt.sed_source_receipt_id,
                    sed_receipt.sed_issued_at,
                    sed_receipt.sed_query_text,
                    sed_receipt.sed_cat_gen,
                    sed_receipt.sed_rest_gen,
                    json.dumps(list(sed_receipt.sed_original_ids), ensure_ascii=False),
                    json.dumps(list(sed_receipt.sed_retained_ids), ensure_ascii=False),
                    json.dumps(list(sed_receipt.sed_backfilled_ids), ensure_ascii=False),
                    json.dumps(list(sed_receipt.sed_final_ids), ensure_ascii=False),
                    json.dumps(sed_slots_json, ensure_ascii=False),
                ),
            )

    @staticmethod
    def _sed_slot_to_dict(sed_slot: SeedBatchBackfillSlot) -> Dict[str, Any]:
        return {
            "sed_position": sed_slot.sed_position,
            "sed_original_id": sed_slot.sed_original_id,
            "sed_original_family": sed_slot.sed_original_family,
            "sed_status": sed_slot.sed_status,
            "sed_vacancy_reason": sed_slot.sed_vacancy_reason,
            "sed_filled_id": sed_slot.sed_filled_id,
            "sed_filled_family": sed_slot.sed_filled_family,
            "sed_pick_note": sed_slot.sed_pick_note,
        }
