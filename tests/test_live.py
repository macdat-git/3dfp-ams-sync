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
        self.codes = {}                # location_code -> location name, as 3DFP has them now
        self.occupied = {}             # location -> spool in it: answers 409 with occupant_short_code
        self.weights = False           # GET returns the spools as 3DFP has them now
        self.lose_answers = 0          # updates that are applied, but whose answer gets lost
        self.full = set()              # locations that are full: 409 without details
        with open(spools_file, encoding="utf-8") as f:
            self.data = {s["short_code"]: dict(s) for s in json.load(f)["data"]}

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        if self.weights:
            return {"data": [dict(s) for s in self.data.values()], "as_of": "2026-11-23T16:00:00Z"}
        return {"data": self.changes, "as_of": "2026-11-23T16:00:00Z"}

    def patch(self, path, body):
        self.calls.append(("PATCH", path, copy.deepcopy(body)))
        if self.fail_next:
            self.fail_next -= 1
            raise urllib.error.URLError("network down")
        out = []
        for op in body:
            if "remaining_grams" in op and "location" not in op and "location_code" not in op:
                sp = self.data[op["short_code"]]
                sp["remaining_grams"] = op["remaining_grams"]
                if not op["remaining_grams"]:
                    sp["location"], sp["location_code"] = "Empty", None
                out.append({k: sp.get(k) for k in ("short_code", "location", "location_code", "remaining_grams")})
                continue
            loc = op.get("location")
            if "location_code" in op:
                loc = self.codes.get(op["location_code"])
            err = None
            if "location_code" in op and loc is None:
                err = {"code": "invalid_location", "message": "x"}
            elif self.occupied.get(loc, op["short_code"]) != op["short_code"]:
                err = {"code": "location_conflict", "message": "x",
                       "details": {"occupant_short_code": self.occupied[loc]}}
            elif loc in self.full:
                err = {"code": "location_conflict", "message": "x"}
            if err:
                out.append({"short_code": op["short_code"], "error": err})
                continue
            if self.occupied:
                self.occupied = {k: v for k, v in self.occupied.items() if v != op["short_code"]}
                self.occupied[loc] = op["short_code"] if loc != HOLD else None
                if loc == HOLD:
                    del self.occupied[loc]
            if loc == HOLD and not self.holding_exists:
                out.append({"short_code": op["short_code"], "error": {"code": "invalid_location", "message": "x"}})
            elif loc in self.conflict_once:
                self.conflict_once.discard(loc)
                out.append({"short_code": op["short_code"], "error": {"code": "location_conflict", "message": "x"}})
            else:
                self.data[op["short_code"]]["location"] = loc
                out.append({"short_code": op["short_code"], "location": loc})
        if self.lose_answers:
            self.lose_answers -= 1
            raise urllib.error.URLError("timed out")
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


    def test_occupant_from_the_error_is_moved_without_a_refresh(self):
        self.writer.holding_ok = True
        loc = "Printer: H2C, AMS: C-2"
        self.api.occupied = {loc: "S6JvRjxU8"}
        self.writer.send([{"short_code": "BHJAuJHhA", "location": loc}], "t", 1000.0)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "S6JvRjxU8", "location": HOLD},
                                                  {"short_code": "BHJAuJHhA", "location": loc}])
        self.assertEqual([c for c in self.api.calls if c[0] == "GET"], [], "3DFP named the spool: no extra request")
        self.assertEqual([r["kind"] for r in self.eng.reviews_out], ["replaced"])

    def test_two_spools_swapping_slots(self):
        self.writer.holding_ok = True
        a, b = "Printer: H2C, AMS: C-1", "Printer: H2C, AMS: C-2"
        self.api.occupied = {a: "S6JvRjxU8", b: "BHJAuJHhA"}
        self.writer.send([{"short_code": "S6JvRjxU8", "location": b}, {"short_code": "BHJAuJHhA", "location": a}],
                         "t", 1000.0)
        self.assertEqual((self.api.data["S6JvRjxU8"]["location"], self.api.data["BHJAuJHhA"]["location"]), (b, a))
        self.assertEqual(self.eng.reviews_out, [], "nothing to ask: both spools ended in their slots")

    def test_full_shelf_is_not_emptied(self):
        self.writer.holding_ok = True
        shelf = "Shelf: Closet Shelf 3"
        self.spools.get("S6JvRjxU8")["location"] = shelf
        self.api.full.add(shelf)
        self.writer.send([{"short_code": "BHJAuJHhA", "location": shelf}], "t", 1000.0)
        self.assertEqual(len(self.api.patches()), 1, "the spools on it stay where they are")
        self.assertEqual([r["kind"] for r in self.eng.reviews_out], ["sync_problem"])

    def test_location_code_survives_a_rename(self):
        self.writer.holding_ok = True
        old, new = "Printer: H2C, AMS: C-2", "Printer: H2C left, AMS: C-2"
        self.spools.learn_locations([{"location": old, "location_code": "Tt1"}])
        self.api.codes = {"Tt1": new}
        self.writer.send([{"short_code": "BHJAuJHhA", "location": old}], "t", 1000.0)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "BHJAuJHhA", "location_code": "Tt1"}])
        self.assertIn("BHJAuJHhA", [s["short_code"] for s in self.spools.at(old)], "still found under the slot's own name")

    def test_unknown_code_falls_back_to_the_name(self):
        self.writer.holding_ok = True
        loc = "Printer: H2C, AMS: C-2"
        self.spools.learn_locations([{"location": loc, "location_code": "GONE"}])
        self.writer.send([{"short_code": "BHJAuJHhA", "location": loc}], "t", 1000.0)
        self.assertEqual(self.api.patches()[-1], [{"short_code": "BHJAuJHhA", "location": loc}])
        self.assertEqual(self.api.data["BHJAuJHhA"]["location"], loc)
        self.assertNotIn(loc.lower(), self.spools.loc_codes)

    def test_codes_are_kept_on_disk(self):
        path = os.path.join(self.dir, "spools_full.json")
        sync.SpoolStore(None, path, self.cfg).learn_locations([{"location": "Shelf: A", "location_code": "q1"}])
        self.assertEqual(sync.SpoolStore(None, path, self.cfg).loc_codes, {"shelf: a": "q1"})


class Connection(LiveBase):
    def setUp(self):
        super().setUp()
        self.saved = {"printers": [{"name": "H2C", "serial": "S1", "ip": "10.0.0.1", "access_code": "x"},
                                   {"name": "P2S", "serial": "S2", "ip": "10.0.0.2", "access_code": "y"}]}
        self.real = (sync.probe.Mqtt, sync.probe.discover, sync.probe.load_conf, sync.probe.save_conf)
        self.tried, self.heard, self.up = [], {}, set()

        def mqtt(ip, user, password):
            self.tried.append(ip)
            if ip not in self.up:
                raise TimeoutError("timed out")
            return "connected to " + ip
        sync.probe.Mqtt = mqtt
        sync.probe.discover = lambda seconds, want=None: self.heard
        sync.probe.load_conf = lambda: copy.deepcopy(self.saved)
        sync.probe.save_conf = lambda conf: setattr(self, "saved", conf)

    def tearDown(self):
        sync.probe.Mqtt, sync.probe.discover, sync.probe.load_conf, sync.probe.save_conf = self.real
        super().tearDown()

    def test_new_address_is_found_by_serial_and_saved(self):
        self.heard, self.up = {"S1": {"ip": "10.0.0.9"}}, {"10.0.0.9"}
        p = dict(self.saved["printers"][0])
        self.assertEqual(sync.connect(p), "connected to 10.0.0.9")
        self.assertEqual([r["ip"] for r in self.saved["printers"]], ["10.0.0.9", "10.0.0.2"])
        self.assertEqual(p["ip"], "10.0.0.9")

    def test_address_not_saved_when_the_printer_refuses(self):
        self.heard = {"S1": {"ip": "10.0.0.9"}}
        with self.assertRaises(OSError):
            sync.connect(dict(self.saved["printers"][0]))
        self.assertEqual(self.tried, ["10.0.0.1", "10.0.0.9"])
        self.assertEqual(self.saved["printers"][0]["ip"], "10.0.0.1")

    def reach(self, now):
        return sync.Reach(self.eng, self.cfg, self.dir, ["H2C"], now)

    def fail_for(self, r, start, seconds):
        for t in range(int(start), int(start + seconds) + 1, 60):
            r.problem("H2C", "timed out", t)
            r.tick(t)

    def offline(self):
        return [i for i in self.eng.reviews_out if i["kind"] == "printer_offline"]

    def test_offline_alert_once_and_closed_on_return(self):
        r = self.reach(1000)
        self.fail_for(r, 1000, 23 * 3600)
        self.assertEqual(self.offline(), [])
        self.fail_for(r, 1000 + 23 * 3600, 5 * 3600)
        self.assertEqual(len(self.offline()), 1)
        r2 = self.reach(1000 + 29 * 3600)          # service restarted: still the same outage
        self.fail_for(r2, 1000 + 29 * 3600, 3600)
        self.assertEqual(len(self.offline()), 1)
        r2.seen("H2C", 1000 + 31 * 3600)
        self.assertEqual([i for i in sync.load_reviews(self.eng.review_path) if i.get("open")], [])

    def test_no_alert_right_after_sleep(self):
        r = self.reach(1000)
        self.fail_for(r, 1000, 1200)
        later = 1000 + 60 * 3600                    # the PC slept for 60 hours
        self.fail_for(r, later, 300)
        self.assertEqual(self.offline(), [])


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


class OutOfRequests(LiveBase):
    """2026-12-28: the monthly requests ran out, the PC restarted, and the service didn't start any more."""

    def http(self, code):
        return urllib.error.HTTPError("u", code, "x", {}, None)

    def test_starts_with_the_saved_list_and_catches_up(self):
        cache = os.path.join(self.dir, "spools_full.json")
        shutil.copy(SPOOLS, cache)
        store = sync.SpoolStore(self.api, cache, self.cfg)
        real = self.api.get
        def refuse(path, params=None):
            raise self.http(429)
        self.api.get = refuse
        store.start(1000.0)
        self.assertGreater(len(store.by_code), 10)
        store.catch_up(1000.0 + 60)
        self.api.get = real
        self.api.changes = [dict(self.api.data["8xNofxbRT"], location="Shelf: New")]
        self.api.calls.clear()
        store.catch_up(1000.0 + 600)
        self.assertEqual(self.api.calls, [], "not asked too often")
        store.catch_up(1000.0 + 1801)
        self.assertEqual(store.get("8xNofxbRT")["location"], "Shelf: New")
        store.catch_up(1000.0 + 9000)
        self.assertEqual(len(self.api.calls), 1, "up to date: no more requests")
        again = sync.SpoolStore(None, None, self.cfg)
        again.load_file(cache)
        self.assertEqual(again.get("8xNofxbRT")["location"], "Shelf: New", "the saved list follows the changes")

    def test_wrong_key_or_no_saved_list_still_stops(self):
        for code, cache in ((401, SPOOLS), (429, os.path.join(self.dir, "none.json"))):
            def refuse(path, params=None):
                raise self.http(code)
            self.api.get = refuse
            with self.assertRaises(urllib.error.HTTPError):
                sync.SpoolStore(self.api, cache, self.cfg).start(1000.0)

    def test_the_count_of_last_month_is_forgotten(self):
        q = sync.Quota()
        self.assertIsNone(q.remaining)
        q.remaining = 47
        self.assertEqual(q.remaining, 47)
        q._month = (2026, 11)
        self.assertIsNone(q.remaining)

    def test_the_saved_list_is_not_taken_for_what_you_set(self):
        s = {"location": self.spools.get("8xNofxbRT")["location"]}
        self.assertEqual(self.eng._set_in_3dfp(s, {}, [], never_set=True), "8xNofxbRT")
        self.spools.behind = 1000.0
        self.assertIsNone(self.eng._set_in_3dfp(s, {}, [], never_set=True))

    def wait(self, code="8xNofxbRT", at="Printer: H2C, AMS: C-2"):
        self.api.data[code]["location"] = at
        self.spools.by_code[code]["location"] = at
        self.api.remaining = 47
        self.api.calls.clear()
        self.writer.send([{"short_code": code, "location": HOLD}], "unloaded from H2C AMS C-2", 1000.0)
        self.writer.flush(1000.0 + 3600)
        self.assertEqual((len(self.writer.outbox), self.api.calls), (1, []), "no request is spent while it waits")
        self.api.remaining = 900

    def test_a_move_that_waited_is_still_sent(self):
        self.wait()
        self.writer.flush(1000.0 + 90000)
        self.assertEqual((self.writer.outbox, self.api.data["8xNofxbRT"]["location"]), ([], HOLD))

    def test_not_when_the_spool_is_back_in_a_slot(self):
        self.wait()
        self.eng.slots["H2C|ams|2|1"] = {"occupant": "8xNofxbRT", "label": "H2C AMS C-2", "location": "Printer: H2C, AMS: C-2"}
        self.writer.flush(1000.0 + 90000)
        self.assertEqual((self.writer.outbox, self.api.patches()), ([], []))

    def test_not_when_it_was_moved_in_3dfp_meanwhile(self):
        for old_version in (False, True):
            self.wait()
            if old_version:      # saved without "was"
                del self.writer.outbox[0]["was"]
                self.eng.slots["H2C|ams|2|1"] = {"occupant": None, "label": "H2C AMS C-2", "location": "Printer: H2C, AMS: C-2"}
            self.api.changes = [dict(self.api.data["8xNofxbRT"], location="Printer: P2S, AMS: A-3")]
            self.writer.flush(1000.0 + 90000 * (2 if old_version else 1))
            self.assertEqual((self.writer.outbox, self.api.patches()), ([], []))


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
