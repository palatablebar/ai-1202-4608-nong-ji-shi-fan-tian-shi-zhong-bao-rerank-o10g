"""M8 试种回执空位补位服务集成测试：检疫拦截、名录回退、同科优先与世代幂等。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from seedpacket.db_store import AgronomyLedger
from seedpacket.seed_loader import load_sed_baseline_seed
from seedpacket.crop_normalizer.service import SeedBatchLexiconService
from seedpacket.variety_books.service import SeedBatchCatalogService
from seedpacket.quarantine_rules.service import SeedBatchRestrictionService
from seedpacket.plot_recall.service import SeedBatchRecallService
from seedpacket.trial_manifest.service import SeedBatchAuditService
from seedpacket.slot_backfill.service import SeedBatchBackfillNotFoundError, SeedBatchBackfillService

SED_AT = "2026-12-02T10:00:00Z"


class TestSeedBatchBackfillService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AgronomyLedger(Path(self._tmp.name) / "seedpacket.sqlite3")
        load_sed_baseline_seed(self.store.connection)
        conn = self.store.connection
        self.lex = SeedBatchLexiconService(conn)
        self.cat = SeedBatchCatalogService(conn)
        self.rest = SeedBatchRestrictionService(conn)
        self.recall = SeedBatchRecallService()
        self.audit = SeedBatchAuditService(conn)
        self.svc = SeedBatchBackfillService(conn, self.lex, self.cat, self.rest, self.recall, self.audit)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _issue_source_receipt(self):
        items = self.cat.list_sed_items()
        parsed = self.lex.parse_sed_request("耐旱春玉米包 示范田", SED_AT)
        vis = self.rest.evaluate_sed_items(items, SED_AT, None)
        rec = self.recall.retrieve_sed_candidates(parsed, items, vis, "")
        bundle = self._telemetry_gen(items)
        from seedpacket.seasonal_reranker.service import SeedBatchRankerService

        ranker = SeedBatchRankerService(self.store.connection)
        plan = ranker.rank_sed_candidates(rec, items, bundle, 5, "subj-bf", "layer_bf", SED_AT)
        return self.audit.issue_sed_receipt(
            parsed, vis, plan, self.cat.current_sed_cat_gen(), bundle.sed_tel_gen, SED_AT
        )

    def _telemetry_gen(self, items):
        from seedpacket.soil_moisture_feed.service import SeedBatchTelemetryService

        return SeedBatchTelemetryService(self.store.connection).resolve_sed_bundle(items, SED_AT)

    def test_missing_source_receipt_rejected(self) -> None:
        with self.assertRaises(SeedBatchBackfillNotFoundError):
            self.svc.backfill_sed_receipt("TRL-DOES-NOT-EXIST", SED_AT)

    def test_no_change_backfill_keeps_all_retained_and_is_idempotent(self) -> None:
        """名录与检疫世代均未变：全部原位保留，重试不新增补位回执。"""
        slip = self._issue_source_receipt()
        first = self.svc.backfill_sed_receipt(slip.sed_receipt_id, SED_AT)
        self.assertFalse(first.sed_reused)
        self.assertEqual(first.sed_original_ids, slip.sed_item_ids)
        self.assertEqual(first.sed_retained_ids, slip.sed_item_ids)
        self.assertEqual(first.sed_backfilled_ids, ())
        self.assertEqual(first.sed_final_ids, slip.sed_item_ids)
        self.assertTrue(all(s.sed_status == "SED_SLOT_RETAINED" for s in first.sed_slots))

        # 重试：名录与检疫世代都没变，回读同一条补位回执，不新增。
        again = self.svc.backfill_sed_receipt(slip.sed_receipt_id, SED_AT)
        self.assertTrue(again.sed_reused)
        self.assertEqual(again.sed_backfill_id, first.sed_backfill_id)
        stored = self.svc.list_sed_backfills_for_receipt(slip.sed_receipt_id)
        self.assertEqual(len(stored), 1)

    def test_quarantine_blocked_intercepted_before_recall_and_backfilled(self) -> None:
        """检疫改版拦截现行禁播品种，空位由合规候选补位且禁播项绝不进入补位结果。"""
        # 先发布一个额外合规品种，保证禁播后仍有未占用候选可补位。
        spare_rows = [
            {
                "item_id": "SED-807",
                "title": "耐旱春播谷子试种包 禾本科M3",
                "zone": "谷子科组",
                "code": "ML-DRT-03",
                "tags": ["耐旱", "春播", "示范田", "谷子"],
                "base_metric": 0.91,
                "base_score": 0.88,
                "exposure_pos": 3,
                "is_new": True,
                "window_start": "2026-01-01T00:00:00Z",
                "window_end": "2027-04-01T00:00:00Z",
            }
        ]
        self.cat.stage_sed_batch("bf-spare", spare_rows, "2026-12-02T09:50:00Z")
        self.cat.publish_sed_batch("bf-spare", 1, "2026-12-02T09:55:00Z")

        slip = self._issue_source_receipt()
        target = "SED-801"
        self.assertIn(target, slip.sed_item_ids)
        rest_gen_before = self.rest.current_sed_rest_gen()
        self.rest.set_sed_restriction(
            {
                "item_id": target,
                "reason": "SEED_QUARANTINE_EMBARGO",
                "win_start": "2026-01-01T00:00:00Z",
                "win_end": "2027-01-01T00:00:00Z",
                "suspended": True,
            },
            "2026-12-02T10:30:00Z",
        )
        self.assertEqual(self.rest.current_sed_rest_gen(), rest_gen_before + 1)

        bf = self.svc.backfill_sed_receipt(slip.sed_receipt_id, "2026-12-02T10:35:00Z")
        self.assertFalse(bf.sed_reused)
        # 禁播品种不在保留与最终名单，也未被当作补位候选。
        self.assertNotIn(target, bf.sed_retained_ids)
        self.assertNotIn(target, bf.sed_final_ids)
        self.assertNotIn(target, bf.sed_backfilled_ids)
        blocked_slot = next(s for s in bf.sed_slots if s.sed_original_id == target)
        self.assertEqual(blocked_slot.sed_status, "SED_SLOT_BACKFILLED")
        self.assertEqual(blocked_slot.sed_vacancy_reason, "SED_VACANCY_QUARANTINE_BLOCKED")
        # 其它未禁播且仍在名录的品种原位保留。
        for other in [i for i in slip.sed_item_ids if i != target]:
            self.assertIn(other, bf.sed_retained_ids)
        # 最终名单长度等于原名单（有足够合规候选），且补位品种不与保留品种重复。
        self.assertEqual(len(bf.sed_final_ids), len(slip.sed_item_ids))
        self.assertEqual(len(set(bf.sed_final_ids)), len(bf.sed_final_ids))
        self.assertEqual(len(bf.sed_backfilled_ids), 1)
        # 检疫禁播项即便同科也不会被召回补进。
        self.assertTrue(all(s.sed_filled_id != target for s in bf.sed_slots))

    def test_telemetry_only_change_does_not_create_new_backfill(self) -> None:
        """仅遥测世代推进（名录/检疫未变）时，重试仍回读同一补位回执。"""
        slip = self._issue_source_receipt()
        first = self.svc.backfill_sed_receipt(slip.sed_receipt_id, SED_AT)
        from seedpacket.soil_moisture_feed.service import SeedBatchTelemetryService

        SeedBatchTelemetryService(self.store.connection).ingest_sed_point(
            {
                "item_id": "SED-802",
                "value": 0.8,
                "unit": "ratio",
                "schema_ver": "v2",
                "sampled_at": "2026-12-02T12:00:00Z",
                "ingested_at": "2026-12-02T12:02:00Z",
            },
            "2026-12-02T12:05:00Z",
        )
        again = self.svc.backfill_sed_receipt(slip.sed_receipt_id, "2026-12-02T12:10:00Z")
        self.assertEqual(again.sed_backfill_id, first.sed_backfill_id)
        self.assertTrue(again.sed_reused)

    def test_catalog_restore_marks_missing_variety_and_backfills(self) -> None:
        """名录发布再回退后，新增品种从在线目录消失，按名录缺失空位补位。"""
        slip = self._issue_source_receipt()
        valid_rows = [
            {
                "item_id": "SED-807",
                "title": "耐旱春播谷子试种包 禾本科M3",
                "zone": "谷子科组",
                "code": "ML-DRT-03",
                "tags": ["耐旱", "春播", "示范田", "谷子"],
                "base_metric": 0.91,
                "base_score": 0.88,
                "exposure_pos": 3,
                "is_new": True,
                "window_start": "2026-01-01T00:00:00Z",
                "window_end": "2027-04-01T00:00:00Z",
            }
        ]
        self.cat.stage_sed_batch("bf-batch", valid_rows, "2026-12-02T11:00:00Z")
        self.cat.publish_sed_batch("bf-batch", 1, "2026-12-02T11:05:00Z")  # catalog -> 2
        # 再发一条查询拿到含 SED-807 的回执，然后回滚到世代 1。
        items = self.cat.list_sed_items()
        parsed = self.lex.parse_sed_request("耐旱 春播 示范田 谷子", "2026-12-02T11:08:00Z")
        vis = self.rest.evaluate_sed_items(items, "2026-12-02T11:08:00Z", None)
        rec = self.recall.retrieve_sed_candidates(parsed, items, vis, "")
        bundle = self._telemetry_gen(items)
        from seedpacket.seasonal_reranker.service import SeedBatchRankerService

        ranker = SeedBatchRankerService(self.store.connection)
        plan = ranker.rank_sed_candidates(rec, items, bundle, 5, "subj-bf2", "layer_bf2", "2026-12-02T11:08:00Z")
        slip2 = self.audit.issue_sed_receipt(
            parsed, vis, plan, self.cat.current_sed_cat_gen(), bundle.sed_tel_gen, "2026-12-02T11:08:00Z"
        )
        self.assertIn("SED-807", slip2.sed_item_ids)

        self.cat.restore_sed_generation(1, 2, "2026-12-02T11:12:00Z")  # catalog -> 3, content == gen 1
        present = {it.seed_id for it in self.cat.list_sed_items()}
        self.assertNotIn("SED-807", present)

        bf = self.svc.backfill_sed_receipt(slip2.sed_receipt_id, "2026-12-02T11:15:00Z")
        missing_slot = next(s for s in bf.sed_slots if s.sed_original_id == "SED-807")
        self.assertEqual(missing_slot.sed_vacancy_reason, "SED_VACANCY_CATALOG_MISSING")
        self.assertNotIn("SED-807", bf.sed_final_ids)
        # 原回执内仍存在于回退后名录且可播的品种保持原位。
        for keep in [i for i in slip2.sed_item_ids if i in present]:
            self.assertIn(keep, bf.sed_retained_ids)
        # 补位回执可完整回读并保留逐槽位审计。
        reloaded = self.svc.load_sed_backfill(bf.sed_backfill_id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.sed_final_ids, bf.sed_final_ids)
        self.assertEqual(len(reloaded.sed_slots), len(slip2.sed_item_ids))


if __name__ == "__main__":
    unittest.main()
