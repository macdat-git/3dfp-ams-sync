"""Engine tests: recorded captures from 2026-11-23, plus swaps built on a real H2C status message.

    python -I tests/test_sync.py         (no printer, no API key, no network)
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import sync  # noqa: E402

FX = os.path.join(HERE, "fixtures")
SPOOLS = os.path.join(FX, "spools_full.json")
H2C = os.path.join(FX, "H2C_20261123_143102.jsonl")
P2S = os.path.join(FX, "P2S_20261123_143102.jsonl")
HOLD = sync.DEFAULTS["holding_location"]


def first_full(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = json.loads(line)["msg"]
            ams = (m.get("print") or {}).get("ams")
            if isinstance(ams, dict) and "tray_exist_bits" in ams:
                return m


BASE = first_full(H2C)


def close_logs():
    for h in list(sync.log.handlers):
        h.close()
        sync.log.removeHandler(h)


def tray(uid, slot):
    for u in BASE["print"]["ams"]["ams"]:
        if int(u["id"]) == uid:
            for t in u["tray"]:
                if int(t["id"]) == slot:
                    return copy.deepcopy(t)


class H2CSim:
    """Holds a mutable copy of a real H2C status message and feeds it to an engine."""

    def __init__(self, eng, t0=1000000.0):
        self.eng, self.t, self.m = eng, t0, copy.deepcopy(BASE)
        self.feed()

    def _ams(self):
        return self.m["print"]["ams"]

    def _bits(self, key, bit, on):
        v = int(self._ams()[key], 16)
        v = v | (1 << bit) if on else v & ~(1 << bit)
        self._ams()[key] = "%x" % v

    def _unit(self, uid):
        return next(u for u in self._ams()["ams"] if int(u["id"]) == uid)

    def pull(self, uid, slot):
        u = self._unit(uid)
        u["tray"] = [t for t in u["tray"] if int(t["id"]) != slot]
        b = sync.exist_bit(uid, slot)
        for k in ("tray_exist_bits", "tray_read_done_bits", "tray_reading_bits"):
            self._bits(k, b, False)

    def insert(self, uid, slot):
        b = sync.exist_bit(uid, slot)
        self._bits("tray_exist_bits", b, True)
        self._bits("tray_reading_bits", b, True)

    def read_done(self, uid, slot, t):
        b = sync.exist_bit(uid, slot)
        self._bits("tray_reading_bits", b, False)
        self._bits("tray_read_done_bits", b, True)
        u = self._unit(uid)
        t = dict(t, id=str(slot))
        u["tray"] = [x for x in u["tray"] if int(x["id"]) != slot] + [t]

    def set_remain(self, uid, slot, remain):
        for x in self._unit(uid)["tray"]:
            if int(x["id"]) == slot:
                x["remain"] = remain

    def feed(self, advance=0, msg=None):
        self.t += advance
        self.eng.on_message("H2C", msg or copy.deepcopy(self.m), self.t)
        self.eng.tick(self.t)

    def wait(self, seconds, step=2):
        end = self.t + seconds
        while self.t < end:
            self.feed(step)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ams-sync-test-")
        sync.setup_logging(self.dir, console=False)
        self.spools = sync.SpoolStore(cfg=sync.DEFAULTS)
        self.spools.load_file(SPOOLS)
        self.sent = []
        self.eng = sync.Engine(copy.deepcopy(sync.DEFAULTS), self.spools,
                               sync.DryRunWriter(self.dir, self.spools, out=self.sent), sync.Notifier(False), self.dir)
        self.eng.reviews_out = []
        self.sim = H2CSim(self.eng)

    def tearDown(self):
        close_logs()
        shutil.rmtree(self.dir, ignore_errors=True)

    def ops(self):
        return [op for b in self.sent for op in b["ops"]]

    def kinds(self):
        return [r["kind"] for r in self.eng.reviews_out]


class RecordedCaptures(unittest.TestCase):
    def test_reseat_rfid_and_handset_make_no_updates(self):
        """14:31 A-3 RFID spool pulled and put back; 14:35 A-4 untagged spool pulled, put back, set on screen."""
        d = tempfile.mkdtemp(prefix="ams-sync-replay-")
        try:
            sync.setup_logging(d, console=False)
            eng, sent, reviews = sync.replay([H2C, P2S], SPOOLS, d)
            self.assertEqual(sent, [], "a re-seated spool must not produce 3DFP updates")
            self.assertEqual(reviews, [])
            a3 = eng.slots["H2C|ams|0|2"]
            self.assertEqual(a3["state"], "OCCUPIED")
            self.assertFalse(a3["confirmed"], "first-run occupant that didn't match the printer stays unconfirmed")
            self.assertEqual(eng.tags, {}, "no tag may be written to an unconfirmed occupant")
            a4 = eng.slots["H2C|ams|0|3"]
            self.assertEqual((a4["state"], a4["occupant"]), ("OCCUPIED", "sVe89eMpm"))
            rec = {r["slot"] for r in sync.load_json(os.path.join(d, "reconcile.json"), [])}
            self.assertIn("H2C AMS A-1", rec)
            self.assertIn("H2C AMS HT-A-1", rec)   # ASA pulled before the capture; 3DFP still has it there
            self.assertNotIn("H2C AMS B-4", rec)   # Silk+ Blue matches
        finally:
            close_logs()
            shutil.rmtree(d, ignore_errors=True)


class Swaps(Base):
    def test_rfid_swap_picked_by_weight(self):
        s = self.sim
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(20)
        new = dict(tray(0, 0), tag_uid="AAAA111100000100", tray_uuid="AB" * 16, remain=-1)  # another red PLA Basic
        s.read_done(0, 0, new); s.feed(19)
        s.set_remain(0, 0, 21); s.feed(20)
        self.assertEqual(self.ops(), [
            {"short_code": "8xNofxbRT", "location": HOLD},
            {"short_code": "wj6ozYvgV", "location": "Printer: H2C, AMS: A-1",
             "bambu_tag_id": "AAAA111100000100", "bambu_spool_id": "AB" * 16}])
        self.assertEqual(self.kinds(), ["replaced"])
        s.wait(400)
        self.assertEqual(len(self.ops()), 2, "nothing more after the grace period")

    def test_rfid_ambiguous_goes_to_review(self):
        s = self.sim
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(20)
        white = dict(tray(0, 0), tag_uid="BBBB222200000100", tray_uuid="CD" * 16, tray_color="FFFFFFFF", remain=28)
        s.read_done(0, 0, white); s.feed(19)
        self.assertEqual(self.ops(), [{"short_code": "8xNofxbRT", "location": HOLD}])
        self.assertEqual(self.kinds(), ["replaced", "unknown_spool"])
        self.assertGreaterEqual(len(self.eng.reviews_out[-1]["candidates"]), 2)
        self.assertIsNone(self.eng.slots["H2C|ams|0|0"]["occupant"])

    def test_rfid_read_done_before_slot_is_listed(self):
        """15:07 live dry run: the old spool's values were taken for the new one until the slot was reported again."""
        s = self.sim
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(30)
        b = sync.exist_bit(0, 0)
        s._bits("tray_reading_bits", b, False); s._bits("tray_read_done_bits", b, True)
        s.feed(1); s.feed(1)                    # read done, slot not listed yet
        white = dict(tray(0, 0), tag_uid="4602B6EA00000100", tray_uuid="EF" * 16, tray_color="FFFFFFFF", remain=-1)
        s.read_done(0, 0, white); s.feed(2)
        s.set_remain(0, 0, 28); s.wait(20)
        self.assertEqual(self.sent, [{"why": "H2C AMS A-1: unidentified spool",
                                      "ops": [{"short_code": "8xNofxbRT", "location": HOLD}]}],
                         "one batch; the red spool's tag must not count as 'same spool back'")
        self.assertIn("28%", self.eng.reviews_out[-1]["message"], "waits for the fill level")

    def test_rfid_tag_changed_in_place(self):
        s = self.sim
        new = dict(tray(0, 0), tag_uid="AAAA111100000100", tray_uuid="AB" * 16, remain=-1)
        s.read_done(0, 0, new); s.feed(2)
        s.set_remain(0, 0, 21); s.wait(10)
        self.assertEqual(self.ops()[-1]["short_code"], "wj6ozYvgV")

    def other_side(self, t):
        return dict(t, tag_uid="CCCC333300000100")

    def test_rfid_move_read_from_the_other_side(self):
        """2026-12-24 01:35: a PETG spool moved from the P2S to the H2C, loaded the other way round, went to To Review."""
        s = self.sim
        blue = tray(1, 3)
        s.pull(1, 3); s.feed(5)
        s.insert(2, 2); s.feed(25)
        s.read_done(2, 2, self.other_side(blue)); s.feed(19)
        self.assertEqual(self.ops()[-1]["short_code"], "BHJAuJHhA")
        self.assertEqual(self.ops()[-1]["location"], "Printer: H2C, AMS: C-3")
        s.wait(400)
        self.assertEqual(len(self.ops()), 2, "the move cancels B-4's departure")
        self.assertNotIn("unknown_spool", self.kinds())

    def test_rfid_known_by_the_spool_id_in_3dfp(self):
        """The spool sat on a shelf: only 3DFP's record of its spool ID links the other tag to it."""
        s = self.sim
        red = dict(tray(0, 0), tag_uid="AAAA111100000100", tray_uuid="AB" * 16, remain=50)
        self.spools.by_code["wj6ozYvgV"]["spool_properties"] = {"bambu_tray_uuid": "ab" * 16, "bambu_tag_uid": "9999"}
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(20)
        s.read_done(0, 0, red); s.feed(19)
        self.assertEqual(self.ops()[-1], {"short_code": "wj6ozYvgV", "location": "Printer: H2C, AMS: A-1"},
                         "3DFP keeps the tag it has")
        self.assertEqual(self.eng.tags["AAAA111100000100"], "wj6ozYvgV")

    def test_rfid_other_side_in_place_is_no_swap(self):
        s = self.sim
        self.eng.slots["H2C|ams|1|3"]["confirmed"] = True
        s.read_done(1, 3, self.other_side(tray(1, 3))); s.wait(400)
        self.assertEqual((self.ops(), self.kinds()), ([], []))
        self.assertEqual(self.eng.tags.get("CCCC333300000100"), "BHJAuJHhA")

    def test_spool_with_another_id_is_no_candidate(self):
        iv = sync.ident(dict(tray(0, 0), tray_uuid="AB" * 16))
        codes = lambda: {c[1]["short_code"] for c in self.eng._candidates(iv, True, self.eng.slots["H2C|ams|0|0"])}
        self.assertIn("wj6ozYvgV", codes())
        self.spools.by_code["wj6ozYvgV"]["spool_properties"] = {"bambu_tray_uuid": "CD" * 16}
        self.assertNotIn("wj6ozYvgV", codes())

    def unidentified_white(self):
        s = self.sim
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(20)
        s.read_done(0, 0, dict(tray(0, 0), tag_uid="BBBB222200000100", tray_uuid="CD" * 16, tray_color="FFFFFFFF", remain=28))
        s.feed(19)
        self.assertIsNone(self.eng.slots["H2C|ams|0|0"]["occupant"])
        return self.eng.reviews_out[-1]["candidates"]

    def refresh_stub(self, change=None):
        calls = []
        def refresh(now, force=False, low_ok=False):
            if not force:
                return False
            calls.append(now)
            if change:
                change()
            self.spools.last_refresh = now
            return True
        self.spools.refresh_if_stale = refresh
        return calls

    def test_spool_set_in_3dfp_answers_the_question(self):
        code = self.unidentified_white()[0]
        calls = self.refresh_stub(lambda: self.spools.by_code[code].update(location="Printer: H2C, AMS: A-1"))
        n = len(self.ops())
        self.sim.wait(700, step=10)
        self.assertEqual(self.eng.slots["H2C|ams|0|0"]["occupant"], code)
        self.assertEqual(self.ops()[n:], [{"short_code": code, "location": "Printer: H2C, AMS: A-1",
                                           "bambu_tag_id": "BBBB222200000100", "bambu_spool_id": "CD" * 16}])
        items = sync.load_reviews(self.eng.review_path)
        self.assertEqual([i["id"] for i in items if i["kind"] == "unknown_spool" and i["open"]], [])
        self.assertEqual(len(calls), 1)

    def test_wrong_spool_set_in_3dfp_is_not_taken(self):
        self.unidentified_white()
        self.refresh_stub(lambda: self.spools.by_code["wj6ozYvgV"].update(location="Printer: H2C, AMS: A-1"))   # red
        n = len(self.ops())
        self.sim.wait(700, step=10)
        self.assertIsNone(self.eng.slots["H2C|ams|0|0"]["occupant"])
        self.assertEqual(self.ops()[n:], [])

    def test_rechecks_are_few(self):
        for s in self.eng.slots.values():   # only the slot under test is unknown
            if s["state"] == "OCCUPIED" and not s["occupant"]:
                s["values"] = None
        self.unidentified_white()
        calls = self.refresh_stub()
        for _ in range(3 * 24 * 12):   # three days, no answer
            self.sim.t += 300
            self.eng.check_unknown(self.sim.t)
        self.assertEqual(len(calls), len(sync.DEFAULTS["recheck_minutes"]))

    def test_untagged_spool_set_in_3dfp_while_waiting(self):
        """2026-12-24 C-3: an untagged spool never set on the printer; setting it in 3DFP is enough."""
        s = self.sim
        s.pull(0, 3); s.feed(5); s.wait(320, step=10)     # the old spool has gone to To Review
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, dict(tray(0, 3), tray_info_idx="GFA01", tray_type="PLA", tray_color="AE835BFF")); s.feed(20)
        self.refresh_stub(lambda: self.spools.by_code["c2c9h5NLA"].update(location="Printer: H2C, AMS: A-4"))
        n = len(self.ops())
        s.wait(700, step=10)
        self.assertEqual(self.eng.slots["H2C|ams|0|3"]["occupant"], "c2c9h5NLA")
        self.assertEqual(self.ops()[n:], [], "3DFP has it there already")
        self.assertNotIn("unknown_spool", self.kinds())

    def test_spool_set_in_3dfp_when_the_printer_has_no_filament_set(self):
        """2026-12-25 13:01 P2S A-3: the spool set in 3DFP was moved to To Review, because the printer reported no settings."""
        s, loc = self.sim, "Printer: H2C, AMS: A-4"
        blank = dict(tray(0, 3), tray_info_idx="", tray_type="", tray_color="", tray_sub_brands="")
        s.pull(0, 3); s.feed(5); s.wait(320, step=10)
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, blank); s.feed(20)
        self.spools.by_code["c2c9h5NLA"].update(location=loc)
        n, k = len(self.ops()), len(self.kinds())
        s.wait(700, step=10)
        slot = self.eng.slots["H2C|ams|0|3"]
        self.assertEqual((slot["occupant"], self.ops()[n:], self.kinds()[k:]), ("c2c9h5NLA", [], []))
        # then you set the filament on the printer, in a colour that's only roughly the spool's
        s.feed(30, msg={"print": {"command": "ams_filament_setting", "ams_id": 0, "slot_id": 3, "tray_id": 3,
                                  "tray_info_idx": "GFA00", "tray_type": "PLA", "tray_color": "FF6A13FF", "result": "success"}})
        s.read_done(0, 3, dict(blank, tray_info_idx="GFA00", tray_type="PLA", tray_color="FF6A13FF")); s.wait(60)
        self.assertEqual((slot["occupant"], self.ops()[n:], self.kinds()[k:]), ("c2c9h5NLA", [], []))

    def test_spool_set_in_3dfp_beats_restored_settings(self):
        """2026-12-24 15:17 H2C C-3: the printer still had the last spool's settings."""
        s = self.sim
        s.pull(0, 3); s.feed(5); s.wait(320, step=10)
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, tray(0, 3)); s.feed(20)                 # red PETG restored; the spool is brown PLA
        self.spools.by_code["c2c9h5NLA"].update(location="Printer: H2C, AMS: A-4")
        n = len(self.ops())
        s.wait(700, step=10)
        self.assertEqual((self.eng.slots["H2C|ams|0|3"]["occupant"], self.ops()[n:]), ("c2c9h5NLA", []))

    def chosen_in_3dfp(self, state="FINISH", **spool):
        """An untagged spool in A-4 with nothing set on the printer; you put it there in 3DFP. -> the commands sent"""
        s, out = self.sim, []
        self.eng.setters["H2C"] = out.append
        s.m["print"]["gcode_state"] = state
        s.pull(0, 3); s.feed(5); s.wait(320, step=10)
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, dict(tray(0, 3), tray_info_idx="", tray_type="", tray_color="", tray_sub_brands="")); s.feed(20)
        self.spools.by_code["c2c9h5NLA"].update(location="Printer: H2C, AMS: A-4", **spool)
        s.wait(700, step=10)
        self.assertEqual(self.eng.slots["H2C|ams|0|3"]["occupant"], "c2c9h5NLA")
        return out

    def test_sets_the_filament_on_the_printer(self):
        out = self.chosen_in_3dfp(material="PETG", material_type="High Speed Matte", rgb="#456df1")
        self.assertEqual(len(out), 1, "sent once")
        self.assertEqual([out[0][k] for k in ("command", "ams_id", "slot_id", "tray_info_idx", "tray_type", "tray_color",
                                              "nozzle_temp_min", "nozzle_temp_max")],
                         ["ams_filament_setting", 0, 3, "GFG99", "PETG", "456DF1FF", 220, 270])
        n = len(self.ops())
        self.sim.feed(5, msg={"print": dict(out[0], result="success")})
        self.sim.read_done(0, 3, dict(tray(0, 3), tray_info_idx="GFG99", tray_type="PETG", tray_color="456DF1FF")); self.sim.wait(60)
        self.assertEqual((self.eng.slots["H2C|ams|0|3"]["occupant"], self.ops()[n:], len(out)), ("c2c9h5NLA", [], 1))

    def test_filament_is_set_after_the_print(self):
        out = self.chosen_in_3dfp(state="RUNNING")
        self.assertEqual(out, [])
        self.sim.m["print"]["gcode_state"] = "FINISH"
        self.sim.wait(20)
        self.assertEqual([m["tray_type"] for m in out], ["PLA"])

    def test_printer_refuses_the_filament(self):
        out = self.chosen_in_3dfp()
        k = len(self.kinds())
        for _ in range(2):
            self.sim.feed(5, msg={"print": dict(out[0], result="failed", reason="mqtt message verify failed")})
        self.assertEqual((self.kinds()[k:], self.eng.setters), (["not_set"], {}))

    def test_filament_not_set_without_the_option(self):
        self.chosen_in_3dfp()
        self.eng.setters.clear()
        self.assertFalse(sync.DEFAULTS.get("set_filament"))
        slot = self.eng.slots["H2C|ams|0|3"]
        slot["to_set"] = None
        self.eng._from_3dfp(slot, "c2c9h5NLA")
        self.assertIsNone(slot["to_set"])

    def test_filament_setting(self):
        def f(mat, kind="Basic", rgb="#010203"):
            m = sync.filament_setting({"material": mat, "material_type": kind, "rgb": rgb}, 128, 0)
            return m and (m["tray_info_idx"], m["tray_type"], m["ams_id"], m["tray_color"])
        self.assertEqual(f("PETG", "CF"), ("GFG98", "PETG-CF", 128, "010203FF"))
        self.assertEqual(f("TPU", "95A"), ("GFU99", "TPU", 128, "010203FF"))
        self.assertEqual([f("PLA", "Support"), f("PA", "GF"), f("HIPS"), f("PLA", "Silk", "#111111,#222222"), f("PLA", rgb=None)],
                         [None] * 5)

    def test_live_slots_for_the_plugin(self):
        s, seen = self.sim, []
        real, sync.write_plugin_marker = sync.write_plugin_marker, lambda cfg, now, live=None: seen.append(live)
        try:
            feed = sync.PluginFeed({}, self.eng, 0)
            feed.tick(s.t); feed.tick(s.t + 5)
            self.assertEqual(len(seen), 1, "nothing changed")
            s.pull(0, 0); s.feed(5); feed.tick(s.t)
            s.insert(0, 0); s.feed(5); feed.tick(s.t)
            feed.tick(s.t + 200)
        finally:
            sync.write_plugin_marker = real
        a1 = [x["H2C"]["slots"]["AMS: A-1"] for x in seen]
        self.assertEqual([x["state"] for x in a1], ["loaded", "empty", "reading", "reading"])
        self.assertEqual((a1[0]["code"], a1[1]["type"], a1[1]["color"]), ("8xNofxbRT", "PLA", "#C12E1F"))
        self.assertEqual(seen[-1]["H2C"]["seen"], int(s.t))

    def test_unload_without_replacement_after_grace(self):
        s = self.sim
        s.pull(129, 0); s.feed(5)
        s.wait(290)
        self.assertEqual(self.ops(), [], "still inside the grace period")
        s.wait(20)
        self.assertEqual(self.ops(), [{"short_code": "oUWEq7poM", "location": HOLD}])
        self.assertEqual(self.kinds(), ["unloaded"])

    def test_rfid_move_between_slots(self):
        s = self.sim
        blue = tray(1, 3)                       # B-4 Silk+ Blue, matches 3DFP (BHJAuJHhA)
        s.pull(1, 3); s.feed(5)
        s.insert(2, 2); s.feed(25)              # into C-3: empty on the printer, 3DFP says SUNLU Matte Gray
        s.read_done(2, 2, blue); s.feed(19)
        self.assertEqual(self.ops(), [
            {"short_code": "PNoNKytDK", "location": HOLD},
            {"short_code": "BHJAuJHhA", "location": "Printer: H2C, AMS: C-3",
             "bambu_tag_id": blue["tag_uid"], "bambu_spool_id": blue["tray_uuid"]}])
        s.wait(400)
        self.assertEqual(len(self.ops()), 2, "the move cancels B-4's departure")

    def test_handset_new_spool_confirmed_on_screen(self):
        s = self.sim
        old = tray(0, 3)                        # A-4: untagged red SUNLU PETG (GFSNL08)
        s.pull(0, 3); s.feed(5)
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, old); s.feed(20)      # printer restores the previous settings
        self.assertEqual(self.ops(), [])
        s.feed(30, msg={"print": {"command": "ams_filament_setting", "ams_id": 0, "slot_id": 3, "tray_id": 3,
                                  "tray_info_idx": "GFA01", "tray_type": "PLA", "tray_color": "ae835bff",
                                  "result": "success"}})
        expected = [{"short_code": "sVe89eMpm", "location": HOLD},
                    {"short_code": "c2c9h5NLA", "location": "Printer: H2C, AMS: A-4"}]
        self.assertEqual(self.ops(), expected)
        s.wait(6)                               # reports still carry the old values for a few seconds
        s.read_done(0, 3, dict(old, tray_info_idx="GFA01", tray_type="PLA", tray_color="AE835BFF"))
        s.wait(700, step=10)
        self.assertEqual(self.ops(), expected, "the printer catching up is not a second edit")

    def test_handset_not_confirmed_same_settings_is_same_spool(self):
        s = self.sim
        old = tray(0, 3)
        s.pull(0, 3); s.feed(5)
        s.insert(0, 3); s.feed(25)
        s.read_done(0, 3, old); s.feed(20)
        s.wait(700, step=10)
        self.assertEqual(self.ops(), [])
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.eng.slots["H2C|ams|0|3"]["occupant"], "sVe89eMpm")

    def test_state_survives_restart(self):
        s = self.sim
        s.pull(129, 0); s.feed(5)
        self.eng.dirty = True
        self.eng.save()
        eng2 = sync.Engine(copy.deepcopy(sync.DEFAULTS), self.spools,
                           sync.DryRunWriter(self.dir, self.spools, out=self.sent), sync.Notifier(False), self.dir)
        eng2.reviews_out = []
        self.assertFalse(eng2.first_run)
        s.eng = eng2
        s.wait(320)
        self.assertEqual(self.ops(), [{"short_code": "oUWEq7poM", "location": HOLD}])


CATALOG = [   # rows as /filaments returns them (from the 3DFP catalog, 2026-11-26)
    {"id": 3352, "brand_key": "bambu-lab", "brand_name": "Bambu Lab", "material_key": "pla", "material": "PLA",
     "material_type_key": "silk-plus", "material_type": "Silk+", "color": "Rose Gold (13206)", "rgb": "#BA9594",
     "bambu_filament_id": "GFA06", "discontinued": False},
    {"id": 3106, "brand_key": "bambu-lab", "brand_name": "Bambu Lab", "material_key": "pla", "material": "PLA",
     "material_type_key": "silk-plus", "material_type": "Silk+", "color": "Blue (13604)", "rgb": "#008BDA",
     "bambu_filament_id": "GFA06", "discontinued": False},
    {"id": 9001, "brand_key": "bambu-lab", "brand_name": "Bambu Lab", "material_key": "pla", "material": "PLA",
     "material_type_key": "matte", "material_type": "Matte", "color": "Fake Rose", "rgb": "#BA9594",
     "bambu_filament_id": "GFA01", "discontinued": False},   # same colour code, other filament code
]


class StubApi:
    remaining = 900

    def __init__(self, catalog=CATALOG):
        self.catalog, self.gets, self.posts = catalog, [], []

    def get(self, path, params=None):
        params = dict(params or {})
        self.gets.append((path, params))
        q = (params.get("q") or "").upper()
        rows = [r for r in self.catalog if r["brand_key"] == params.get("brand")
                and (q in r["rgb"].upper() or q in ("%s %s" % (r["material"], r["material_type"])).upper())]
        page, limit = params.get("page", 1), params.get("limit", 25)
        return {"data": rows[(page - 1) * limit: page * limit]}

    def post(self, path, body):
        self.posts.append((path, body))
        r = next(x for x in self.catalog if x["id"] == body["filament_id"])
        return {"created": True, "spool": {
            "short_code": "NEW12345", "filament_id": r["id"], "brand_name": r["brand_name"], "material": r["material"],
            "material_type": r["material_type"], "color": r["color"], "rgb": r["rgb"],
            "remaining_grams": body.get("remaining_grams", 1000), "location": "Shelf", "notes": body.get("notes"),
            "bambu_tag_id": body.get("bambu_tag_id"), "bambu_spool_id": body.get("bambu_spool_id"),
            "bambu_filament_id": r["bambu_filament_id"]}}


ROSE = {"tray_info_idx": "GFA06", "tray_type": "PLA", "tray_sub_brands": "PLA Silk+", "tray_color": "BA9594FF",
        "cols": ["BA9594FF"], "tag_uid": "ABCD000100000100", "tray_uuid": "12" * 16, "tray_weight": "1000"}


class AutoCreate(Base):
    def setUp(self):
        super().setUp()
        for sp in self.spools.all():   # the fixture's Rose Gold Silk+ is used up for these tests
            if sp.get("filament_id") == 3352:
                sp["remaining_grams"] = 0
        self.api = StubApi()
        self.eng.creator = sync.SpoolCreator(self.api, self.spools, self.eng.cfg, self.dir, dry_run=False)
        self.notes = []
        self.eng.notify = lambda title, body: self.notes.append(body)

    def insert_rfid(self, tray_values, remain=43):
        s = self.sim
        s.pull(0, 0); s.feed(5)
        s.insert(0, 0); s.feed(20)
        s.read_done(0, 0, dict(tray(0, 0), **dict(tray_values, remain=-1))); s.feed(19)
        s.set_remain(0, 0, remain); s.feed(20)

    def test_unknown_rfid_spool_is_added_and_placed(self):
        iv = sync.ident(ROSE)
        self.assertEqual(self.eng._candidates(iv, True, None), [], "the fixture has no rose gold Silk+")
        self.insert_rfid(ROSE)
        self.assertEqual(len(self.api.posts), 1)
        path, body = self.api.posts[0]
        self.assertEqual(path, "/my/spools")
        self.assertEqual((body["filament_id"], body["bambu_tag_id"], body["bambu_spool_id"], body["remaining_grams"]),
                         (3352, "ABCD000100000100", "12" * 16, 430))
        self.assertNotIn("location", body, "the engine places it, so displacement and conflicts work as usual")
        self.assertEqual(self.ops(), [{"short_code": "8xNofxbRT", "location": HOLD},
                                      {"short_code": "NEW12345", "location": "Printer: H2C, AMS: A-1"}])
        self.assertEqual(self.eng.tags["ABCD000100000100"], "NEW12345")
        self.assertEqual(self.eng.slots["H2C|ams|0|0"]["occupant"], "NEW12345")
        self.assertEqual(self.kinds(), ["replaced"], "no 'which spool is this?' item")
        self.assertTrue(any("NEW12345" in n for n in self.notes))
        self.assertEqual(self.api.gets[0][1]["q"], "BA9594", "the exact colour code is searched first")
        self.assertEqual(len(self.api.gets), 1)

    def test_product_line_search_when_colour_code_differs(self):
        self.insert_rfid(dict(ROSE, tray_color="BB9694FF", cols=["BB9694FF"]))
        self.assertEqual([g[1]["q"] for g in self.api.gets], ["BB9694", "PLA Silk+"])
        self.assertEqual(self.api.posts[0][1]["filament_id"], 3352)

    def test_not_in_catalog_goes_to_review(self):
        self.insert_rfid(dict(ROSE, tray_info_idx="GFA99"))
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.kinds(), ["replaced", "unknown_spool"])
        self.assertIn("not added to 3DFP automatically", self.eng.reviews_out[-1]["message"])

    def test_owned_filament_is_not_duplicated(self):
        self.spools.by_code["OWNED0001"] = {"short_code": "OWNED0001", "brand": "Bambu Lab", "material": "PLA",
                                            "material_type": "Silk+", "color": "Rose Gold", "rgb": "#806060",
                                            "remaining_grams": 500, "location": "Shelf: B1", "filament_id": 3352}
        self.insert_rfid(ROSE)
        self.assertEqual(self.api.posts, [])
        self.assertIn("OWNED0001", self.eng.reviews_out[-1]["message"])

    def test_multicolour_and_ambiguous_are_not_added(self):
        self.insert_rfid(dict(ROSE, cols=["BA9594FF", "008BDAFF"]))
        self.assertEqual(self.api.posts, [])
        self.assertIn("multi-colour", self.eng.reviews_out[-1]["message"])

    def test_matching_spool_wins_over_creation(self):
        blue = tray(1, 3)                       # Silk+ Blue: BHJAuJHhA is in 3DFP
        self.insert_rfid(dict(blue, tag_uid="FFFF000100000100"))
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.api.gets, [], "no catalog search when a spool matches")

    def test_off_switch(self):
        self.eng.cfg["auto_create"] = False
        self.insert_rfid(ROSE)
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.kinds(), ["replaced", "unknown_spool"])

    def test_plugin_toggle_off(self):
        self.eng.creator.enabled = lambda: False
        self.insert_rfid(ROSE)
        self.assertEqual((self.api.posts, self.api.gets), ([], []))
        self.assertIn("turned off in the 3DFP plugin's settings", self.eng.reviews_out[-1]["message"])

    def test_plugin_settings_found_and_marker_written(self):
        root = os.path.join(self.dir, "plugin_data")
        cloud = os.path.join(root, "_subscribed", "u", "ours")
        other = os.path.join(root, "_subscribed", "u", "another_plugin")
        old = os.path.join(root, "threedfp_profiles")
        for d, s in ((old, {"api_key": "3dfp_old", "slot_spools": {}}), (other, {"api_key": "x", "token": 1}),
                     (cloud, {"api_key": "3dfp_new", "slot_spools": {}, "ams_add_spools": False})):
            os.makedirs(d)
            sync.save_json(os.path.join(d, "settings.json"), s)
        os.utime(os.path.join(old, "settings.json"), (1, 1))
        saved = sync.match.PLUGIN_DATA
        sync.match.PLUGIN_DATA = root
        try:
            self.assertEqual(sync.match.plugin_settings_path(), os.path.join(cloud, "settings.json"))
            self.assertFalse(sync.plugin_add_spools())
            sync.write_plugin_marker(self.eng.cfg, 0)
            self.assertTrue(os.path.exists(os.path.join(cloud, sync.PLUGIN_MARKER)))
        finally:
            sync.match.PLUGIN_DATA = saved

    def test_dry_run_creates_nothing(self):
        self.eng.creator = sync.SpoolCreator(self.api, self.spools, self.eng.cfg, self.dir, dry_run=True)
        self.insert_rfid(ROSE)
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.ops()[-1], {"short_code": "DRYABCD00", "location": "Printer: H2C, AMS: A-1"})
        logged = sync.load_json_lines(os.path.join(self.dir, "dryrun.jsonl"))
        self.assertTrue(any("post" in x for x in logged))


if __name__ == "__main__":
    unittest.main(verbosity=2)
