"""Live writer, review answers and rescan planning, against a fake 3DFP API.

    python -I tests/test_live.py
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import sync  # noqa: E402
from test_sync import SPOOLS, H2C, P2S, BASE, H2CSim, first_full, tray, close_logs  # noqa: E402

HOLD = sync.DEFAULTS["holding_location"]


class FakeApi:
    def __init__(self, spools_file):
        self.remaining = 900
        self.calls = []
        self.holding_exists = True
        self.conflict_once = set()     # locations that answer location_conflict on first placement
        self.fail_next = 0             # network failures before success
        self.changes = []              # rows returned by GET updated_since
        with open(spools_file, encoding="utf-8") as f:
            self.data = {s["short_code"]: dict(s) for s in json.load(f)["data"]}

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        return {"data": self.changes, "as_of": "2026-11-23T16:00:00Z"}

    def patch(self, path, body):
        self.calls.append(("PATCH", path, copy.deepcopy(body)))
        if self.fail_next:
            self.fail_next -= 1
            raise urllib.error.URLError("network down")
        out = []
        for op in body:
            loc = op.get("location")
            if loc == HOLD and not self.holding_exists:
                out.append({"short_code": op["short_code"], "error": {"code": "invalid_location", "message": "x"}})
            elif loc in self.conflict_once:
                self.conflict_once.discard(loc)
                out.append({"short_code": op["short_code"], "error": {"code": "location_conflict", "message": "x"}})
            else:
                self.data[op["short_code"]]["location"] = loc
                out.append({"short_code": op["short_code"], "location": loc})
        return {"data": out}

    def patches(self):
        return [c[2] for c in self.calls if c[0] == "PATCH"]


class LiveBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ams-live-test-")
        sync.setup_logging(self.dir, console=False)
        self.cfg = copy.deepcopy(sync.DEFAULTS)
        self.cfg["mode"] = "live"
        self.api = FakeApi(SPOOLS)
        self.spools = sync.SpoolStore(self.api, None, self.cfg)
        self.spools.load_file(SPOOLS)
        self.spools.as_of = "2026-11-23T15:00:00Z"
        self.writer = sync.LiveWriter(self.api, self.dir, self.spools, self.cfg)
        self.eng = sync.Engine(self.cfg, self.spools, self.writer, sync.Notifier(False), self.dir, dry_run=False)
        self.eng.reviews_out = []

    def tearDown(self):
        close_logs()
        shutil.rmtree(self.dir, ignore_errors=True)


class Writer(LiveBase):
    def test_success_updates_cache_and_logs(self):
        self.writer.send([{"short_code": "8xNofxbRT", "location": HOLD}], "t", 1000.0)
        self.assertEqual(self.spools.get("8xNofxbRT")["location"], HOLD)
        self.assertEqual(self.writer.outbox, [])
        self.assertEqual(len(self.api.patches()), 1, "a holding-only batch is one request")
        self.writer.send([{"short_code": "wj6ozYvgV", "location": "Printer: H2C, AMS: A-1"}], "t", 1001.0)
        self.assertEqual(len(self.api.patches()), 2)
        self.assertEqual(len(sync.load_json_lines(self.writer.sent_path)), 2)

    def test_missing_holding_location_waits_and_reviews(self):
        self.api.holding_exists = False
        ops = [{"short_code": "8xNofxbRT", "location": HOLD},
               {"short_code": "wj6ozYvgV", "location": "Printer: H2C, AMS: A-1"}]
        self.writer.send(ops, "t", 1000.0)
        self.assertEqual(len(self.writer.outbox), 1, "batch kept for retry")
        self.assertEqual(self.api.patches(), [[ops[0]]], "the placement is not sent while the slot can't be freed")
        self.assertEqual([r["kind"] for r in self.eng.reviews_out], ["sync_problem"])
        self.api.holding_exists = True
        self.writer.flush(1000.0 + 3600)
        self.assertEqual(self.writer.outbox, [])
        self.assertEqual(self.spools.get("wj6ozYvgV")["location"], "Printer: H2C, AMS: A-1")

    def test_network_failure_retries(self):
        self.api.fail_next = 1
        self.writer.holding_ok = True
        self.writer.send([{"short_code": "wj6ozYvgV", "location": "Printer: H2C, AMS: A-1"}], "t", 1000.0)
        self.assertEqual(len(self.writer.outbox), 1)
        self.writer.flush(1010.0)
        self.assertEqual(len(self.writer.outbox), 1, "not before the retry time")
        self.writer.flush(1000.0 + 61)
        self.assertEqual(self.writer.outbox, [])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "outbox.json")))

    def test_conflict_moves_unknown_occupant_then_retries(self):
        self.writer.holding_ok = True
        loc = "Printer: H2C, AMS: C-2"
        self.api.conflict_once.add(loc)
        squatter = dict(self.spools.get("S6JvRjxU8"), location=loc)
        self.api.changes = [squatter]   # 3DFP has a spool there that the local copy didn't know about
        self.writer.send([{"short_code": "BHJAuJHhA", "location": loc}], "t", 1000.0)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "S6JvRjxU8", "location": HOLD},
                                                  {"short_code": "BHJAuJHhA", "location": loc}])
        self.assertEqual(self.spools.get("BHJAuJHhA")["location"], loc)


class Answers(LiveBase):
    def test_answer_unknown_spool_places_it_and_learns_tag(self):
        sim = H2CSim(self.eng)
        self.writer.holding_ok = True
        sim.pull(0, 0); sim.feed(5)
        sim.insert(0, 0); sim.feed(20)
        white = dict(tray(0, 0), tag_uid="BBBB222200000100", tray_uuid="CD" * 16, tray_color="FFFFFFFF", remain=28)
        sim.read_done(0, 0, white); sim.feed(19)
        item = [r for r in self.eng.reviews_out if r["kind"] == "unknown_spool"][-1]
        sync.append_jsonl(self.eng.inbox_path, {"id": item["id"], "action": "answer", "value": "DL7cUFD7Q"})
        sim.feed(1)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "DL7cUFD7Q", "location": "Printer: H2C, AMS: A-1",
                                                   "bambu_tag_id": "BBBB222200000100", "bambu_spool_id": "CD" * 16}])
        self.assertEqual(self.eng.tags["BBBB222200000100"], "DL7cUFD7Q")
        open_ids = [i["id"] for i in sync.load_reviews(self.eng.review_path) if i.get("open")]
        self.assertNotIn(item["id"], open_ids)
        # the same tag later is matched exactly, with no question
        sim.pull(0, 0); sim.feed(5)
        sim.insert(0, 0); sim.feed(20)
        sim.read_done(0, 0, white); sim.feed(19)
        self.assertEqual(self.eng.slots["H2C|ams|0|0"]["occupant"], "DL7cUFD7Q")

    def test_assign_slot(self):
        sim = H2CSim(self.eng)
        self.writer.holding_ok = True
        sync.append_jsonl(self.eng.inbox_path, {"action": "assign", "slot": "H2C AMS A-4", "value": "shRREUSwK"})
        sim.feed(1)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "sVe89eMpm", "location": HOLD},
                                                  {"short_code": "shRREUSwK", "location": "Printer: H2C, AMS: A-4"}])
        s = self.eng.slots["H2C|ams|0|3"]
        self.assertEqual((s["occupant"], s["confirmed"]), ("shRREUSwK", True))

    def test_correcting_printer_settings_keeps_assigned_spool(self):
        """B-2: assigned SUNLU Transparent Clear while the printer still said Matte Caramel, then corrected on screen."""
        sim = H2CSim(self.eng)
        self.writer.holding_ok = True
        sync.append_jsonl(self.eng.inbox_path, {"action": "assign", "slot": "H2C AMS B-2", "value": "QHLUUgr6K"})
        sim.feed(1)
        n = len(self.api.patches())
        clear = self.spools.get("QHLUUgr6K")["rgb"].lstrip("#").upper() + "FF"
        sim.feed(30, msg={"print": {"command": "ams_filament_setting", "ams_id": 1, "slot_id": 1, "tray_id": 1,
                                    "tray_info_idx": "GFL99", "tray_type": "PLA", "tray_color": clear,
                                    "result": "success"}})
        sim.read_done(1, 1, dict(tray(1, 1), tray_info_idx="GFL99", tray_color=clear))
        sim.wait(60)
        self.assertEqual(len(self.api.patches()), n, "no 3DFP change: the assigned spool stays")
        self.assertEqual(self.eng.slots["H2C|ams|1|1"]["occupant"], "QHLUUgr6K")

    def test_answer_location_for_held_spool(self):
        self.writer.holding_ok = True
        sim = H2CSim(self.eng)
        sim.pull(129, 0); sim.feed(5); sim.wait(310)
        item = [r for r in self.eng.reviews_out if r["kind"] == "unloaded"][-1]
        sync.append_jsonl(self.eng.inbox_path, {"id": item["id"], "action": "answer",
                                                "value": "Shelf: Closet Shelf 3"})
        sim.feed(1)
        self.assertEqual(self.api.data["oUWEq7poM"]["location"], "Shelf: Closet Shelf 3")


class Plan(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ams-plan-test-")
        sync.setup_logging(self.dir, console=False)
        cfg = copy.deepcopy(sync.DEFAULTS)
        self.spools = sync.SpoolStore(cfg=cfg)
        self.spools.load_file(SPOOLS)
        self.eng = sync.Engine(cfg, self.spools, sync.DryRunWriter(self.dir, self.spools), sync.Notifier(False),
                               self.dir, fresh=True)
        self.eng.on_message("H2C", copy.deepcopy(BASE), 1000.0)
        self.eng.on_message("P2S", first_full(P2S), 1000.0)
        self.rows = {r["slot"]: r for r in sync.build_plan(self.eng)}

    def tearDown(self):
        close_logs()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_rows(self):
        r = self.rows
        self.assertEqual((r["H2C AMS B-4"]["status"], r["H2C AMS B-4"]["pick"]), ("ok", "BHJAuJHhA"))
        self.assertEqual((r["H2C AMS A-1"]["status"], r["H2C AMS A-1"]["pick"]), ("clear", "wj6ozYvgV"))
        self.assertEqual((r["H2C AMS B-2"]["status"], r["H2C AMS B-2"]["pick"]), ("clear", "c2c9h5NLA"))
        self.assertEqual((r["P2S External 255"]["status"], r["P2S External 255"]["pick"]), ("clear", "doLCpbMcf"))
        self.assertEqual(r["H2C AMS C-3"]["status"], "clear")          # empty slot, 3DFP still has a spool there
        self.assertEqual(r["H2C AMS A-2"]["status"], "choose")

    def test_ops_order_and_no_double_use(self):
        rows = sorted(self.rows.values(), key=lambda x: x["n"])
        ops, decided = sync.plan_ops(rows, {}, False, HOLD)
        holds = [o for o in ops if o["location"] == HOLD]
        self.assertEqual(ops[:len(holds)], holds, "all holding moves first")
        self.assertNotIn("doLCpbMcf", [o["short_code"] for o in holds], "picked elsewhere, so not held")
        codes = [o["short_code"] for o in ops if o["location"] != HOLD]
        self.assertEqual(len(codes), len(set(codes)))
        a1 = next(o for o in ops if o["short_code"] == "wj6ozYvgV")
        self.assertEqual(a1["bambu_tag_id"], "3DB7703F00000100")

    def test_vacate_before_placing(self):
        """15:37 live rescan: cLAg29xr2 -> A-2 was sent before uQhENs4cY (still in A-2) moved to C-4."""
        rows = sorted(self.rows.values(), key=lambda x: x["n"])
        n_a2, n_c4 = self.rows["H2C AMS A-2"]["n"], self.rows["H2C AMS C-4"]["n"]
        ops, _ = sync.plan_ops(rows, {n_a2: "cLAg29xr2", n_c4: "uQhENs4cY"}, False, HOLD)
        codes = [o["short_code"] for o in ops]
        self.assertLess(codes.index("uQhENs4cY"), codes.index("cLAg29xr2"))

    def test_choices(self):
        rows = sorted(self.rows.values(), key=lambda x: x["n"])
        n = self.rows["H2C AMS A-2"]["n"]
        ops, decided = sync.plan_ops(rows, {n: "keep"}, False, HOLD)
        self.assertEqual(decided[self.rows["H2C AMS A-2"]["key"]], ("uQhENs4cY", True))
        with self.assertRaises(SystemExit):
            sync.plan_ops(rows, {n: "wj6ozYvgV"}, False, HOLD)     # already used for A-1
        ops, decided = sync.plan_ops(rows, {}, True, HOLD)
        picked = [decided[r["key"]][0] for r in rows if r["status"] == "choose" and r["identical"]]
        self.assertTrue(all(picked))


if __name__ == "__main__":
    unittest.main(verbosity=2)
