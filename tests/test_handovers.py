from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

from app.access import Actor
from app.errors import BusinessError, Forbidden, Missing
from tests.support import CatalogCase, EDITOR, VIEWER

VIEWER_2 = Actor("night-lead", "viewer")

OLD_DELIVERED, OLD_ADOPTED = 1045, 522
NEW_DELIVERED, NEW_ADOPTED = 1047, 523
TOLERANCE = 1e-9


def consultation_events(variant, start, count, delivered_count, sequence=1):
    events = []
    for index in range(count):
        events.append({"id": f"{variant}-c{start + index}", "sequence": sequence, "variant": variant,
                       "delivered": index < delivered_count})
    return events


def receipt_events(variant, start, adopted_count, sequence=1, double_index=0):
    # start 为首张回执对应咨询的序号；adopted_count 笔采用覆盖 start..start+adopted_count-1。
    # 题目场景中只有旧版存在一笔采用两段引文的咨询（两张采用回执）。
    double_index = double_index if variant == "old" else -1
    events = []
    for index in range(adopted_count):
        consultation = f"{variant}-c{start + index}"
        events.append({"id": f"{variant}-r{start + index}", "sequence": sequence,
                       "consultation_id": consultation, "citation_id": f"cite-{variant}-{start + index}"})
        if index == double_index:
            # 同一笔咨询采用两段引文，产生两张回执。
            events.append({"id": f"{variant}-r{start + index}b", "sequence": sequence,
                           "consultation_id": consultation, "citation_id": f"cite-{variant}-{start + index}-b"})
    return events


def chunks(items, size):
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


class HandoverBaselineTests(CatalogCase):
    def seed_baseline(self):
        self.catalog.intake(EDITOR, "consultations",
                            {"events": consultation_events("old", 1, OLD_DELIVERED, OLD_DELIVERED)}, "old-c")
        self.catalog.intake(EDITOR, "consultations",
                            {"events": consultation_events("new", 1, NEW_DELIVERED, NEW_DELIVERED)}, "new-c")
        self.catalog.intake(EDITOR, "receipts",
                            {"events": receipt_events("old", 1, OLD_ADOPTED)}, "old-r")
        self.catalog.intake(EDITOR, "receipts",
                            {"events": receipt_events("new", 1, NEW_ADOPTED)}, "new-r")

    def test_adoption_rates_look_equal_but_snapshot_names_the_leader(self):
        self.seed_baseline()
        reading = self.catalog.effectiveness(VIEWER)
        old, new = reading["variants"]["old"], reading["variants"]["new"]
        # 白班终态：旧版 522 笔采用对应 523 张去重回执（一笔咨询采用两段引文）。
        self.assertEqual((old["delivered"], old["adopted"]), (OLD_DELIVERED, OLD_ADOPTED + 1))
        self.assertEqual(old["adopted_consultations"], OLD_ADOPTED)
        self.assertEqual((new["delivered"], new["adopted"]), (NEW_DELIVERED, NEW_ADOPTED))
        self.assertEqual(new["adopted_consultations"], NEW_ADOPTED)
        # 四舍五入到三位小数时两版采用率相同，单上必须仍能分出领先版。
        self.assertEqual(round(old["adoption_rate"], 3), round(new["adoption_rate"], 3))
        self.assertNotEqual(round(old["adoption_rate"], 4), round(new["adoption_rate"], 4))
        difference = reading["rate_difference"]
        self.assertEqual(difference["exact_fraction"], {"numerator": -1046, "denominator": 1094115})
        self.assertEqual(difference["leader"], "old")
        # 与实收回执按比例核出的差额相差至多十亿分之一。
        reconciled = new["adopted"] / new["delivered"] - old["adopted"] / old["delivered"]
        self.assertLessEqual(abs(difference["new_minus_old"] - reconciled), TOLERANCE)
        self.assertEqual(difference["new_minus_old"], -1046 / 1094115)

    def test_double_citation_is_two_adopted_entries_but_one_consultation_with_two_findable_receipts(self):
        self.seed_baseline()
        detail = self.catalog.consultation_receipts(VIEWER, "old-c1")
        self.assertEqual(detail["receipt_count"], 2)
        self.assertEqual({item["citation_id"] for item in detail["receipts"]},
                         {"cite-old-1", "cite-old-1-b"})
        reading = self.catalog.effectiveness(VIEWER)
        # 同一笔咨询采用两段引文：采用咨询仍是 522 笔，但采用回执/采用笔数为 523。
        self.assertEqual(reading["variants"]["old"]["adopted_consultations"], OLD_ADOPTED)
        self.assertEqual(reading["variants"]["old"]["adopted"], OLD_ADOPTED + 1)
        self.assertEqual(reading["variants"]["old"]["adoption_receipts"], OLD_ADOPTED + 1)

    def test_duplicate_receipt_delivery_is_not_double_counted(self):
        self.seed_baseline()
        replay = receipt_events("old", 1, OLD_ADOPTED)
        result = self.catalog.intake(EDITOR, "receipts", {"events": replay}, "old-r-replay")
        self.assertEqual(result["accepted"], [])
        self.assertEqual(len(result["duplicates"]), OLD_ADOPTED + 1)
        reading = self.catalog.effectiveness(VIEWER)
        self.assertEqual(reading["variants"]["old"]["adoption_receipts"], OLD_ADOPTED + 1)

    def test_receipt_for_same_citation_with_new_id_is_rejected(self):
        self.seed_baseline()
        evil = [{"id": "forged-r1", "sequence": 2, "consultation_id": "old-c1",
                 "citation_id": "cite-old-1"}]
        with self.assertRaisesRegex(BusinessError, "already has a receipt"):
            self.catalog.intake(EDITOR, "receipts", {"events": evil}, "forged")

    def test_unknown_consultation_receipt_is_rejected(self):
        with self.assertRaisesRegex(BusinessError, "unknown consultation"):
            self.catalog.intake(EDITOR, "receipts",
                                {"events": [{"id": "x", "sequence": 1, "consultation_id": "ghost",
                                             "citation_id": "c"}]}, "ghost-key")

    def test_viewer_cannot_intake_but_can_claim_and_read(self):
        self.seed_baseline()
        with self.assertRaises(Forbidden):
            self.catalog.intake(VIEWER, "consultations",
                                {"events": consultation_events("old", 9, 1, 1)}, "denied")
        ticket = self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-1"})
        self.assertEqual(ticket["handover_no"], "H-1")
        self.assertEqual(self.catalog.open_handover(VIEWER, "H-1")["handover_no"], "H-1")
        with self.assertRaises(Missing):
            self.catalog.open_handover(VIEWER, "H-never")

    def test_empty_reading_and_undelivered_consultations_are_excluded(self):
        empty = self.catalog.effectiveness(VIEWER)
        self.assertIsNone(empty["rate_difference"]["new_minus_old"])
        self.assertIsNone(empty["rate_difference"]["leader"])
        self.catalog.intake(EDITOR, "consultations", {"events": [
            {"id": "old-d1", "sequence": 1, "variant": "old", "delivered": True},
            {"id": "old-u1", "sequence": 1, "variant": "old", "delivered": False},
            {"id": "new-d1", "sequence": 1, "variant": "new", "delivered": True}]}, "c")
        self.catalog.intake(EDITOR, "receipts", {"events": [
            {"id": "r1", "sequence": 1, "consultation_id": "old-d1", "citation_id": "c1"}]}, "r")
        reading = self.catalog.effectiveness(VIEWER)
        old = reading["variants"]["old"]
        # 未拿到引文的咨询不计入分母，也不会因为有回执而被计入。
        self.assertEqual(old["consultations"], 2)
        self.assertEqual(old["delivered"], 1)
        self.assertEqual(old["adopted"], 1)
        self.assertEqual(reading["variants"]["new"]["delivered"], 1)
        self.assertEqual(reading["rate_difference"]["leader"], "old")


class HandoverTimingTests(CatalogCase):
    def seed_before_late_receipt(self):
        self.catalog.intake(EDITOR, "consultations",
                            {"events": consultation_events("old", 1, OLD_DELIVERED, OLD_DELIVERED)}, "oc")
        self.catalog.intake(EDITOR, "consultations",
                            {"events": consultation_events("new", 1, NEW_DELIVERED, NEW_DELIVERED)}, "nc")
        self.catalog.intake(EDITOR, "receipts",
                            {"events": receipt_events("old", 1, OLD_ADOPTED - 1)}, "or")
        self.catalog.intake(EDITOR, "receipts",
                            {"events": receipt_events("new", 1, NEW_ADOPTED)}, "nr")
        # 叫号时点旧版 521 笔咨询采用、522 张采用回执（一笔咨询含两段引文，仍只算一笔咨询）。
        early = self.catalog.effectiveness(VIEWER)["variants"]["old"]
        self.assertEqual(early["adopted_consultations"], OLD_ADOPTED - 1)
        self.assertEqual(early["adoption_receipts"], OLD_ADOPTED)

    def late_receipt(self):
        # 叫号时还在途、递单前补到的旧版首张采用回执：这笔咨询已拿到引文但此前没有任何回执。
        return [{"id": "old-late-r", "sequence": 1,
                 "consultation_id": f"old-c{OLD_ADOPTED}", "citation_id": "cite-old-late"}]

    def test_ticket_freezes_a_committed_reading_and_later_receipt_flips_leader_on_new_ticket(self):
        self.seed_before_late_receipt()
        before = self.catalog.effectiveness(VIEWER)
        self.assertEqual(before["variants"]["old"]["adopted_consultations"], OLD_ADOPTED - 1)
        self.assertEqual(before["variants"]["old"]["adopted"], OLD_ADOPTED)
        first = self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-A"})
        self.assertEqual(first["rate_difference"]["leader"], "new")
        self.assertEqual(first["rate_difference"]["exact_fraction"],
                         {"numerator": 1, "denominator": 1094115})
        self.assertEqual(first["variants"]["old"]["adoption_receipts"], OLD_ADOPTED)

        self.catalog.intake(EDITOR, "receipts", {"events": self.late_receipt()}, "late")
        after = self.catalog.effectiveness(VIEWER)
        # 迟到回执足以改变哪版领先：旧版变为 522 笔咨询采用、523 张采用回执。
        self.assertEqual(after["variants"]["old"]["adopted_consultations"], OLD_ADOPTED)
        self.assertEqual(after["variants"]["old"]["adopted"], OLD_ADOPTED + 1)
        self.assertEqual(after["rate_difference"]["leader"], "old")
        self.assertEqual(after["rate_difference"]["exact_fraction"],
                         {"numerator": -1046, "denominator": 1094115})

        # 原单仍是叫号时点的完整读数，断线重试读回原单。
        reopened = self.catalog.open_handover(VIEWER_2, "H-A")
        self.assertEqual(reopened, first)
        # 另开交接号才能看到补到的旧版回执，读数自洽。
        second = self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-B"})
        self.assertEqual(second["variants"]["old"]["adoption_receipts"], OLD_ADOPTED + 1)
        self.assertEqual(second["rate_difference"]["leader"], "old")
        # 新号快照与实时成效完全一致。
        self.assertEqual(second["variants"], after["variants"])

    def test_repeated_claim_of_same_number_returns_identical_snapshot(self):
        self.seed_before_late_receipt()
        first = self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-SAME"})
        self.catalog.intake(EDITOR, "receipts", {"events": self.late_receipt()}, "late-2")
        again = self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-SAME"})
        self.assertEqual(again, first)

    def test_concurrent_claims_of_one_number_share_one_reading(self):
        self.seed_before_late_receipt()
        workers = 8
        gate = Barrier(workers)

        def claim(_):
            gate.wait(timeout=5)
            return self.catalog.claim_handover(VIEWER_2, {"handover_no": "H-RACE"})

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(claim, range(workers)))
        self.assertEqual(results, [results[0]] * workers)
        self.assertEqual(results[0]["handover_no"], "H-RACE")


class HandoverPeakTests(CatalogCase):
    def test_sixteenfold_load_four_counters_under_six_hundred_ms_with_late_writes(self):
        old_total, old_delivered, old_adopted = (value * 16 for value in (OLD_DELIVERED, OLD_DELIVERED, OLD_ADOPTED))
        new_total, new_delivered, new_adopted = (value * 16 for value in (NEW_DELIVERED, NEW_DELIVERED, NEW_ADOPTED))
        batch = 5000
        for variant, total, delivered in (("old", old_total, old_delivered), ("new", new_total, new_delivered)):
            for part, group in enumerate(chunks(consultation_events(variant, 1, total, delivered), batch)):
                self.catalog.intake(EDITOR, "consultations", {"events": group}, f"{variant}-c{part}")
        for variant, adopted in (("old", old_adopted), ("new", new_adopted)):
            # 仅整段装载的首笔咨询带两段引文；按整笔咨询切批保证每批回执不超过 5000 张。
            part = 0
            start = 1
            while start <= adopted:
                size = min(batch - 1, adopted - start + 1)
                events = receipt_events(variant, start, size, double_index=0 if start == 1 else -1)
                self.catalog.intake(EDITOR, "receipts", {"events": events}, f"{variant}-r{part}")
                start += size
                part += 1

        reading = self.catalog.effectiveness(VIEWER)
        self.assertEqual(reading["variants"]["old"]["adopted_consultations"], old_adopted)
        self.assertEqual(reading["variants"]["new"]["adopted_consultations"], new_adopted)
        # 旧版首笔咨询含两段引文，因此采用回执比采用咨询多一张；新版无此情形。
        self.assertEqual(reading["variants"]["old"]["adopted"], old_adopted + 1)
        self.assertEqual(reading["variants"]["new"]["adopted"], new_adopted)

        # 四个柜台同时领取各自的新单。
        numbers = ["PEAK-1", "PEAK-2", "PEAK-3", "PEAK-4"]
        gate = Barrier(4)

        def claim(number):
            gate.wait(timeout=5)
            start = perf_counter()
            ticket = self.catalog.claim_handover(VIEWER_2, {"handover_no": number})
            return number, ticket, perf_counter() - start

        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = list(pool.map(claim, numbers))
        self.assertTrue(all(elapsed <= 0.6 for _, _, elapsed in claimed),
                        [elapsed for _, _, elapsed in claimed])

        # 并发领同一交接号拿到相同读数。
        gate = Barrier(4)

        def same_claim(_):
            gate.wait(timeout=5)
            return self.catalog.claim_handover(VIEWER_2, {"handover_no": "PEAK-SHARED"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            shared = list(pool.map(same_claim, range(4)))
        self.assertTrue(all(item == shared[0] for item in shared))
        self.assertEqual(len({repr(item) for item in shared}), 1)

        # 高峰时也有迟到的旧版记录：一张此前无回执咨询的首张采用回执。
        late_consultation = "old-c8353"
        self.assertEqual(self.catalog.consultation_receipts(VIEWER, late_consultation)["receipt_count"], 0)
        late = [{"id": "peak-late", "sequence": 1, "consultation_id": late_consultation,
                 "citation_id": "cite-peak-late"}]
        self.catalog.intake(EDITOR, "receipts", {"events": late}, "peak-late")
        # 换新幂等键的重放仍要识别为重复送达，不多算一张。
        again = self.catalog.intake(EDITOR, "receipts", {"events": late}, "peak-late-replay")
        self.assertEqual(again["duplicates"], ["peak-late"])
        frozen = self.catalog.open_handover(VIEWER_2, "PEAK-1")
        detail = self.catalog.consultation_receipts(VIEWER, late_consultation)
        self.assertEqual(detail["receipt_count"], 1)
        self.assertIn("peak-late", {item["id"] for item in detail["receipts"]})
        latest = self.catalog.claim_handover(VIEWER_2, {"handover_no": "PEAK-5"})
        self.assertEqual(latest["variants"]["old"]["adoption_receipts"],
                         frozen["variants"]["old"]["adoption_receipts"] + 1)