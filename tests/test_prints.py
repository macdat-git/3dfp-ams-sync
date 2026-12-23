"""A spool that runs out or is swapped during a print: the rest of the print goes to its replacement.

    python -I tests/test_prints.py         (no printer, no API key, no network)

The printer is simulated on a real H2C status message; no real runout has been recorded yet.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import sync  # noqa: E402
from test_sync import SPOOLS, H2CSim, close_logs  # noqa: E402
from test_live import FakeApi, HOLD  # noqa: E402

T0 = 1000000.0
SLOT, KEY, LOC = (0, 0), "H2C|ams|0|0", "Printer: H2C, AMS: A-1"
BACKUP, KEY2, LOC2 = (0, 1), "H2C|ams|0|1", "Printer: H2C, AMS: A-2"
LAYERS = 100
PLA = {"tray_info_idx": "GFSNL03", "tray_type": "PLA", "tray_color": "123456FF", "tray_sub_brands": "", "tag_uid": "0" * 16,
       "tray_uuid": "0" * 32, "remain": -1, "tray_weight": "0"}


class Prints(unittest.TestCase):
    def setUp(self):
        self.dir, self.plugin = tempfile.mkdtemp(prefix="ams-print-"), tempfile.mkdtemp(prefix="ams-plugin-")
        sync.setup_logging(self.dir, console=False)
        self.cfg = copy.deepcopy(sync.DEFAULTS)
        self.cfg["mode"] = "live"
        self.api = FakeApi(SPOOLS)
        self.api.weights = True
        tpl = next(iter(self.api.data.values()))
        self.api.data.clear()          # only the spools of the test
        for code, grams, loc in (("OLD", 0, "Empty"), ("NEW", 900, "Shelf: A"), ("THIRD", 0, "Empty")):
            self.api.data[code] = dict(tpl, short_code=code, brand="X", material="PLA", material_type="", color=code,
                                       rgb="#123456", remaining_grams=grams, location=loc, location_code=None,
                                       bambu_filament_id=None)
        self.start()

    def start(self, sim=None):
        self.spools = sync.SpoolStore(self.api, None, self.cfg)
        self.spools._set([dict(s) for s in self.api.data.values()])
        self.spools.as_of = "x"
        self.eng = sync.Engine(self.cfg, self.spools, sync.LiveWriter(self.api, self.dir, self.spools, self.cfg),
                               sync.Notifier(False), self.dir, dry_run=False)
        self.eng.prints = sync.PrintTracker(self.eng, self.plugin)
        self.eng.reviews_out, self.told = [], []
        self.eng.notify = lambda title, text: self.told.append(text)
        if sim:
            sim.eng = self.eng
            return
        self.sim = H2CSim(self.eng, T0)
        for (a, b), key, code in ((SLOT, KEY, "OLD"), (BACKUP, KEY2, None)):
            self.sim.read_done(a, b, PLA)
            self.sim._bits("tray_exist_bits", sync.exist_bit(a, b), True)
            self.eng.slots[key].update(state="OCCUPIED", occupant=code, confirmed=bool(code), values=sync.ident(PLA),
                                       departing=None)
        self.sim.feed(1)
        self.api.calls.clear()

    def tearDown(self):
        close_logs()
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.plugin, ignore_errors=True)

    # ------------------------------------------------------------ helpers
    def job(self, took=185, after=0, grams=200.0, layers=LAYERS, **extra):
        """200 g over 100 layers: 2 g a layer. 3DFP took what the spool still had."""
        j = {"id": "J1", "t": self.sim.t, "printer": "H2C", "note": "", "layers": layers, "spools": [
            {"code": "OLD", "name": "PLA old", "where": "H2C A-1", "took": took, "after": after,
             "used": [grams * i / layers for i in range(layers + 1)]}]}
        j.update(extra)
        sync.save_json(os.path.join(self.plugin, sync.JOBS_FILE), [j])

    def status(self, state=None, layer=None, feeding=False, n=2, advance=2):
        pr = self.sim.m["print"]
        if state:
            pr.update(gcode_state=state, subtask_id="77", total_layer_num=LAYERS)
        if layer is not None:
            pr["layer_num"] = layer
        if feeding is not False:
            for e in pr["device"]["extruder"]["info"]:
                e["snow"] = 65535
            if feeding:
                pr["device"]["extruder"]["info"][0]["snow"] = feeding[0] * 256 + feeding[1]
        for _ in range(n):
            self.sim.feed(advance)

    def runout(self, layer=60):
        self.status("RUNNING", 1, SLOT)
        self.status("RUNNING", layer, SLOT)
        self.sim.pull(*SLOT)
        self.status()
        self.status("PAUSE", layer, None)

    def put_in(self, tray=PLA, at=SLOT, wait=30):
        self.sim.insert(*at)
        self.sim.feed(2)
        self.sim.read_done(at[0], at[1], tray)
        self.sim.wait(wait)

    def set_on_screen(self, **kw):
        t = dict(PLA, **kw)
        self.sim.feed(2, {"print": {"command": "ams_filament_setting", "result": "success", "ams_id": 0, "slot_id": 0,
                                    "tray_info_idx": t["tray_info_idx"], "tray_type": t["tray_type"],
                                    "tray_color": t["tray_color"]}})

    def grams(self, code):
        return self.api.data[code]["remaining_grams"]

    def swaps(self):
        return sync.load_json(os.path.join(self.plugin, sync.SWAPS_FILE), [])

    def kinds(self):
        return [r["kind"] for r in self.eng.reviews_out]

    # ------------------------------------------------------------ tests
    def test_ran_out_and_replaced_by_hand(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.assertEqual(self.eng.slots[KEY]["state"], "AWAITING")
        self.set_on_screen()       # the same settings as before: still not the spool that ran out
        self.assertEqual(self.eng.slots[KEY]["occupant"], "NEW")
        self.assertEqual(self.grams("NEW"), 900, "nothing is deducted before the print goes on")
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.grams("NEW"), 900 - 81, "200 g, less the 119 g used half-way through layer 60")
        self.assertEqual(self.grams("OLD"), 0)
        self.assertEqual(self.api.data["OLD"]["location"], "Empty", "an empty spool isn't sent to the review shelf")
        self.assertEqual(self.api.data["NEW"]["location"], LOC)
        self.assertEqual(self.kinds(), [])
        self.assertIn("81 g deducted from NEW", self.told[-1])
        e, = self.swaps()
        self.assertEqual([(i["code"], i["grams"], i["after"]) for i in e["items"]], [("NEW", 81, 819)])
        self.status("RUNNING", 100, SLOT)
        self.status("FINISH", 100, None, n=5)
        self.assertEqual(self.grams("NEW"), 819, "deducted once")

    def test_leftover_on_3dfp_is_cleared(self):
        self.job(took=200, after=40)          # 3DFP thought the spool would last
        self.api.data["OLD"].update(remaining_grams=40, location=LOC)
        self.spools.by_code["OLD"].update(remaining_grams=40, location=LOC)
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 61, SLOT)
        self.assertEqual((self.grams("OLD"), self.api.data["OLD"]["location"]), (0, "Empty"))
        self.assertEqual(self.grams("NEW"), 819)
        self.assertEqual([(i["code"], i["grams"]) for i in self.swaps()[0]["items"]], [("NEW", 81), ("OLD", 40)])
        self.assertEqual(self.kinds(), [])

    def test_tail_in_the_tube_counts_for_the_old_spool(self):
        self.job()
        self.status("RUNNING", 60, SLOT)
        self.sim.pull(*SLOT)
        self.status()
        self.status("RUNNING", 62)
        self.status("PAUSE", 62, None)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 62, SLOT)
        self.assertEqual(self.grams("NEW"), 900 - 77)

    def test_ams_auto_refill(self):
        self.job()
        self.eng.slots[KEY2].update(occupant="NEW", confirmed=True)
        self.api.data["NEW"]["location"] = self.spools.by_code["NEW"]["location"] = LOC2
        self.status("RUNNING", 60, SLOT)
        self.sim.pull(*SLOT)
        self.status()
        self.status("RUNNING", 60, BACKUP)
        self.assertEqual(self.grams("NEW"), 819)
        self.sim.wait(400)
        self.assertEqual(self.api.data["OLD"]["location"], "Empty")
        self.assertNotIn("unloaded", self.kinds())

    def test_overnight_and_unknown_spool_waits_for_your_answer(self):
        self.api.data["OTHER"] = dict(self.api.data["NEW"], short_code="OTHER", color="OTHER")
        self.start()
        self.job()
        self.runout(60)
        self.sim.wait(8 * 3600, step=60)
        self.assertEqual(self.kinds(), [], "a spool that ran out isn't reported as unloaded")
        self.put_in()
        self.status("RUNNING", 60, SLOT)
        self.sim.wait(700, step=10)
        self.assertEqual(self.kinds(), ["unknown_spool"])
        self.assertIn("81 g will be deducted", self.eng.reviews_out[0]["message"])
        self.status("FINISH", 100, None)
        self.assertEqual((self.grams("NEW"), self.grams("OTHER")), (900, 900))
        self.start(self.sim)          # the service restarts before you answer
        sync.append_jsonl(self.eng.inbox_path, {"id": 1, "action": "answer", "value": "OTHER"})
        self.sim.feed(2)
        self.sim.feed(2)
        self.assertEqual((self.grams("NEW"), self.grams("OTHER")), (900, 819))

    def test_swapped_with_filament_left_gives_the_rest_back(self):
        self.job(took=200, after=500)
        self.api.data["OLD"].update(remaining_grams=500, location=LOC)
        self.spools.by_code["OLD"].update(remaining_grams=500, location=LOC)
        self.api.data["NEW"]["rgb"] = self.spools.by_code["NEW"]["rgb"] = "#FF0000"
        self.runout(60)
        self.put_in()
        self.set_on_screen(tray_color="FF0000FF")      # another colour on the screen: not the same spool
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.eng.slots[KEY]["occupant"], "NEW")
        self.assertEqual((self.grams("OLD"), self.grams("NEW")), (581, 819))
        self.assertEqual(self.api.data["OLD"]["location"], HOLD)
        self.assertEqual([(i["code"], i["grams"]) for i in self.swaps()[0]["items"]], [("NEW", 81), ("OLD", -81)])

    def test_paused_and_swapped_by_you_is_not_a_runout(self):
        self.job(took=200, after=40)
        self.api.data["OLD"].update(remaining_grams=40, location=LOC)
        self.spools.by_code["OLD"].update(remaining_grams=40, location=LOC)
        self.api.data["NEW"]["rgb"] = self.spools.by_code["NEW"]["rgb"] = "#FF0000"
        self.status("RUNNING", 60, SLOT)
        self.status("PAUSE", 60, SLOT)          # the filament stays loaded in the nozzle
        self.sim.wait(300)
        self.sim.pull(*SLOT)
        self.status()
        self.put_in()
        self.set_on_screen(tray_color="FF0000FF")
        self.status("RUNNING", 60, SLOT)
        self.assertEqual((self.grams("OLD"), self.grams("NEW")), (40 + 81, 819))
        self.assertEqual(self.api.data["OLD"]["location"], HOLD)

    def test_runout_error_and_the_empty_spool_taken_out_later(self):
        self.job()
        self.status("RUNNING", 60, SLOT)
        self.sim.m["print"]["print_error"] = 0x07008011
        self.status("PAUSE", 60, None)
        self.sim.wait(3600, step=30)
        self.sim.pull(*SLOT)
        self.status()
        self.put_in()
        self.set_on_screen()
        self.sim.m["print"]["print_error"] = 0
        self.status("RUNNING", 60, SLOT)
        self.assertEqual((self.grams("OLD"), self.grams("NEW")), (0, 819))
        self.assertEqual(self.api.data["OLD"]["location"], "Empty")
        self.assertIn("ran out", self.told[-1])

    def test_low_quota_still_deducts(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.api.remaining = 50
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.grams("NEW"), 819)

    def test_same_spool_back_changes_nothing(self):
        self.job(took=200, after=500)
        self.api.data["OLD"].update(remaining_grams=500, location=LOC)
        self.spools.by_code["OLD"].update(remaining_grams=500, location=LOC)
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.eng.slots[KEY]["occupant"], "OLD")
        self.assertEqual((self.grams("OLD"), self.grams("NEW")), (500, 900))
        self.assertEqual(self.swaps(), [])

    def test_rfid_spool_back_after_it_was_emptied_gets_its_grams_back(self):
        tag = dict(PLA, tag_uid="AABBCCDD00000100", tray_uuid="F" * 32, remain=5, tray_weight="1000")
        self.sim.read_done(0, 0, tag)
        self.eng.slots[KEY]["values"] = sync.ident(tag)
        self.eng.tags[tag["tag_uid"]] = "OLD"
        self.job(took=200, after=40)
        self.api.data["OLD"].update(remaining_grams=40, location=LOC)
        self.spools.by_code["OLD"].update(remaining_grams=40, location=LOC)
        self.runout(60)
        self.sim.wait(400)
        self.assertEqual(self.grams("OLD"), 0)
        self.put_in(tag)
        self.status("RUNNING", 60, SLOT)
        self.assertEqual((self.grams("OLD"), self.api.data["OLD"]["location"]), (40, LOC))
        self.assertEqual(self.grams("NEW"), 900)

    def test_cancelled_instead_of_refilled(self):
        self.job()
        self.runout(60)
        self.status("FAILED", 60, None)
        self.put_in()
        self.set_on_screen()
        self.status(n=5)
        self.assertEqual(self.grams("NEW"), 900)

    def test_two_runouts(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 60, SLOT)
        self.api.data["NEW"]["remaining_grams"] = 10     # it was nearly empty too
        self.api.data["THIRD"].update(remaining_grams=700, location="Shelf: A")
        self.eng.prints.prints["H2C"]["groups"][0]["after"] = 10
        self.runout(80)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 80, SLOT)
        self.assertEqual(self.eng.slots[KEY]["occupant"], "THIRD")
        self.assertEqual((self.grams("NEW"), self.grams("THIRD")), (0, 700 - 41))
        self.assertEqual(len({e["id"] for e in self.swaps()}), 2)

    def test_lost_answer_is_not_deducted_twice(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.api.lose_answers = 1
        self.status("RUNNING", 60, SLOT)
        self.assertEqual((self.grams("NEW"), self.swaps()), (819, []))
        self.start(self.sim)          # and the service restarts in between
        self.sim.wait(90)
        self.assertEqual(self.grams("NEW"), 819)
        self.assertEqual([(i["code"], i["grams"]) for i in self.swaps()[0]["items"]], [("NEW", 81)])

    def test_network_down_retries(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.api.fail_next = 1
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.grams("NEW"), 900)
        self.sim.wait(90)
        self.assertEqual(self.grams("NEW"), 819)

    def test_undone_print_is_left_alone(self):
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.job(undone=True)
        self.status("RUNNING", 60, SLOT)
        self.assertEqual((self.grams("NEW"), self.swaps()), (900, []))

    def test_another_print_is_not_followed(self):
        self.job(layers=99)
        self.runout(60)
        self.put_in()
        self.status("RUNNING", 60, SLOT)
        self.assertEqual(self.eng.prints.prints["H2C"]["job"], None)
        self.assertEqual(self.grams("NEW"), 900)

    def test_spool_taken_out_after_its_part_of_the_print(self):
        self.job()
        j = sync.load_json(os.path.join(self.plugin, sync.JOBS_FILE), [])
        j[0]["spools"][0]["used"] = [min(200.0, 10.0 * i) for i in range(LAYERS + 1)]     # done by layer 20
        sync.save_json(os.path.join(self.plugin, sync.JOBS_FILE), j)
        self.runout(60)
        self.put_in()
        self.set_on_screen(tray_color="103050FF")
        self.status("RUNNING", 60, None)
        self.assertEqual((self.grams("NEW"), self.swaps()), (900, []))

    def test_new_spool_never_identified(self):
        self.api.data["OTHER"] = dict(self.api.data["NEW"], short_code="OTHER", color="OTHER")
        self.start()
        self.job()
        self.runout(60)
        self.put_in()
        self.set_on_screen()
        self.status("RUNNING", 60, SLOT)
        self.status("RUNNING", 100, SLOT)
        self.status("FINISH", 100, None)
        self.sim.pull(*SLOT)
        self.status()
        self.assertEqual(self.kinds(), ["unknown_spool", "sync_problem"])
        self.assertIn("81 g hasn't been deducted", self.eng.reviews_out[-1]["message"])

    def test_loaded_slots(self):
        info = lambda *v: {"device": {"extruder": {"info": [{"snow": x} for x in v]}}}
        self.assertEqual(sync.fed_slots(info(513, 65279)), {(2, 1)})         # C-2, as an H2C reported it
        self.assertEqual(sync.fed_slots(info(65535)), set())
        self.assertEqual(sync.fed_slots(info(128 * 256)), {(128, 0)})
        self.assertEqual(sync.fed_slots({"ams": {"tray_now": "5"}}), {(1, 1)})
        self.assertEqual(sync.fed_slots({"ams": {"tray_now": "255"}}), set())


if __name__ == "__main__":
    unittest.main()
