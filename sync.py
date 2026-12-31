"""3DFP AMS sync: keep 3dfilamentprofiles.com spool locations in step with Bambu Lab AMS slots.

Mode "dry_run" (the default for a new setup) only logs the 3DFP updates the service decides on, to dryrun.jsonl,
and applies them to its local copy of the spool list. Mode "live" sends them. The printers are only read (plus the
standard "pushall" status request), except one with "set_filament": true in printers.json: there it sets the filament of a slot
whose spool you chose in 3DFP. See DESIGN.md for the rules.

  python sync.py run                 watch both printers; log what would be sent (Ctrl+C to stop)
  python sync.py status              slots, pending departures, open review items, quota
  python sync.py review              list open review items
  python sync.py replay FILE...      feed recorded probe captures through the engine (no printer, no API)

Data: %APPDATA%\\3dfp-ams-sync\\ (printers.json, state.json, review.jsonl, dryrun.jsonl, reconcile.json, sync.log)
"""
import argparse
import copy
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import probe  # noqa: E402  (stdlib MQTT client, config path)
import match  # noqa: E402  (TLS context with Windows roots, colour difference, API key location)

DATA = probe.CONF_DIR
log = logging.getLogger("ams-sync")

DEFAULTS = {
    "mode": "dry_run",           # "live" sends updates to 3DFP; set in printers.json -> "sync": {"mode": "live"}
    "holding_location": "Shelf: To Review",   # the name 3DFP's API uses (a shelf called "To Review")
    "grace_seconds": 300,        # a pulled spool waits this long before going to the holding location
    "confirm_seconds": 600,      # an untagged spool waits this long for you to set it on the screen
    "remain_wait_seconds": 60,   # after an RFID read, wait this long for the fill level
    "rfid_max_dE": 3.0,
    "hand_max_dE": 10.0,
    "refresh_seconds": 900,      # refresh the spool list (changes only) at most this often, and only on events
    "recheck_minutes": [10, 30, 60, 120, 240, 480, 1440],   # after "which spool is this?": see if you set it in 3DFP
    "quota_low": 150,            # below this, stop refreshing the spool list
    "quota_stop": 50,            # below this, updates wait in the outbox
    "notify": True,
    "offline_alert_hours": 24,   # tell you when a printer hasn't been reachable for this long (0: never)
    "split_prints": True,        # a spool replaced during a print: deduct the rest of the print from the new one
    "ran_out_max_left": 150,     # a spool 3DFP expects to hold more than this (g) wasn't empty: it isn't set to 0 g
    "auto_create": True,         # a Bambu RFID spool that 3DFP doesn't have is added to 3DFP (catalog lookup + new spool)
    "external_locations": {  # 3DFP's own names; H2C 254/255 vs Spool 1/2 not verified yet
        "P2S": {"255": "Printer: P2S, External Spool"},
        "H2C": {"254": "Printer: H2C, External Spool 1", "255": "Printer: H2C, External Spool 2"},
    },
}


# =============================================================================== helpers
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def append_jsonl(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def hhmmss(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def _nz(s):
    s = str(s or "")
    return s if s.strip("0") else ""


def ident(t):
    """The fields that say which spool a slot holds (fill level and temperatures excluded)."""
    t = t or {}
    return {"idx": t.get("tray_info_idx") or "", "type": (t.get("tray_type") or "").upper(),
            "color": (t.get("tray_color") or "").upper()[:6], "sub": t.get("tray_sub_brands") or "",
            "tag": _nz(t.get("tag_uid")), "uuid": _nz(t.get("tray_uuid"))}


def same_settings(a, b):
    return bool(a and b) and all(a.get(k) == b.get(k) for k in ("idx", "type", "color"))


def same_ident(a, b):
    return bool(a and b) and same_settings(a, b) and a.get("tag") == b.get("tag")


def same_rfid(a, b):
    """The same Bambu spool: it has an RFID tag on each side with a different tag_uid, and one tray_uuid for both."""
    a, b = a or {}, b or {}
    return bool((a.get("tag") and a["tag"] == b.get("tag")) or (a.get("uuid") and a["uuid"] == b.get("uuid")))


def unit_label(ams_id):
    return chr(65 + ams_id) if ams_id < 128 else "HT-" + chr(65 + ams_id - 128)


def exist_bit(ams_id, slot):
    return ams_id * 4 + slot if ams_id < 128 else 16 + (ams_id - 128)


def describe(sp):
    if not sp:
        return "?"
    return "%s (%s %s %s %s, %sg)" % (sp["short_code"], sp.get("brand"), sp.get("material"),
                                      sp.get("material_type") or "", sp.get("color"), sp.get("remaining_grams"))


# =============================================================================== the Orca plugin's settings
PLUGIN_MARKER = "ams_sync.json"   # in the plugin's data folder: tells the plugin to show the AMS sync settings


def plugin_add_spools():
    """The plugin's "Add new RFID spools to 3DFP" setting (read every time, so a change applies at once)."""
    return bool(load_json(match.plugin_settings_path(), {}).get("ams_add_spools", True))


def live_slots(eng):
    """What the printers report per AMS position, for the plugin: 3DFP can't tell an empty position from a spool it doesn't
    know. {"H2C": {"seen": time of the last message, "slots": {"AMS: A-1": {"state", "code", "type", "color"}}}}; state:
    loaded, unknown (a spool that isn't identified), reading, or empty (type and color are the last spool's)."""
    out = {}
    for key, s in eng.slots.items():
        pv = eng.printers.get(key.split("|")[0])
        if not pv or not pv.ready or ", " not in s["location"]:
            continue
        if key.split("|")[1] == "ams" and int(key.split("|")[2]) not in pv.units:
            continue   # an AMS that isn't connected to this printer any more
        v = s.get("values") or {}
        state = {"EMPTY": "empty", "OCCUPIED": "loaded" if s.get("occupant") else "unknown"}.get(s["state"], "reading")
        out.setdefault(pv.name, {"seen": int(pv.seen), "slots": {}})["slots"][s["location"].split(", ", 1)[1]] = {
            "state": state, "code": s.get("occupant"), "type": v.get("type") or "",
            "color": "#" + v["color"] if v.get("color") else "", "since": s.get("since") if s.get("occupant") else None}
    return out


class PluginFeed:
    """Keeps live_slots in the plugin's folder: written at every change, and every 2 minutes so the plugin sees it's current."""
    EVERY = 120

    def __init__(self, cfg, eng, now):
        self.cfg, self.eng, self.started, self.last, self.at = cfg, eng, now, None, 0

    def tick(self, now):
        live = live_slots(self.eng)
        slots = {p: v["slots"] for p, v in live.items()}
        if slots != self.last or now - self.at >= self.EVERY:
            self.last, self.at = slots, now
            write_plugin_marker(self.cfg, self.started, live)


def write_plugin_marker(cfg, now, live=None):
    folder = os.path.dirname(match.plugin_settings_path())
    if not os.path.isdir(folder):
        return
    try:
        save_json(os.path.join(folder, PLUGIN_MARKER), {
            "service": "3DFP AMS Sync", "mode": cfg.get("mode"), "auto_create": bool(cfg.get("auto_create", True)),
            "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "printers": live or {}})
    except OSError as e:
        log.warning("couldn't write %s for the Orca plugin: %s", PLUGIN_MARKER, e)


# =============================================================================== 3DFP
class Quota:
    """The requests left this month as 3DFP last said; None when not known, or said in an earlier month (they start again on
    the 1st, 00:00 UTC): without that, a service that stopped asking at 50 would never ask again."""
    _left, _month = None, None

    @property
    def remaining(self):
        return self._left if self._month == time.gmtime()[:2] else None

    @remaining.setter
    def remaining(self, n):
        self._left, self._month = n, time.gmtime()[:2]


class Api(Quota):
    def __init__(self):
        path = match.plugin_settings_path()
        self.key = (os.environ.get("THREEDFP_API_KEY") or load_json(path, {}).get("api_key") or "").strip()
        if not self.key:
            raise SystemExit("No 3DFP API key: set THREEDFP_API_KEY, or save the key in the OrcaSlicer 3DFP plugin (%s)"
                             % path)
        self.ctx = match.tls_context()
        self.remaining = None

    def get(self, path, params=None):
        url = match.API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.key, "Accept": "application/json",
                                                   "User-Agent": "3dfp-ams-sync/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                rem = r.headers.get("X-RateLimit-Remaining")
                if rem is not None:
                    self.remaining = int(rem)
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            rem = (e.headers or {}).get("X-RateLimit-Remaining")
            if rem is not None:
                self.remaining = int(rem)
            raise

    def patch(self, path, body):
        return self.send("PATCH", path, body)

    def post(self, path, body):
        return self.send("POST", path, body)

    def send(self, method, path, body):
        req = urllib.request.Request(match.API + path, data=json.dumps(body).encode("utf-8"), method=method,
                                     headers={"Authorization": "Bearer " + self.key, "Accept": "application/json",
                                              "Content-Type": "application/json", "User-Agent": "3dfp-ams-sync/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                rem = r.headers.get("X-RateLimit-Remaining")
                if rem is not None:
                    self.remaining = int(rem)
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            rem = (e.headers or {}).get("X-RateLimit-Remaining")
            if rem is not None:
                self.remaining = int(rem)
            raise


class Transient(Exception):
    """A 3DFP update that should be retried later (network, quota, server error)."""


def _loc(name):
    return (name or "").strip().lower()


class SpoolStore:
    """Local copy of /my/spools. In dry run, the updates the engine decides on are applied here only.
    It also remembers 3DFP's code for each location name it has seen (location_codes.json). A code stays the same when
    the location is renamed, and the API can't list locations, so the codes come from the spools stored in them."""

    def __init__(self, api=None, cache_path=None, cfg=None):
        self.api, self.cache_path, self.cfg = api, cache_path, cfg or DEFAULTS
        self.by_code, self.as_of, self.last_refresh = {}, None, 0
        self.behind = None       # when to try again to read what changed in 3DFP since the saved list (None: up to date)
        self.codes_path = os.path.join(os.path.dirname(cache_path), "location_codes.json") if cache_path else None
        self.loc_codes = load_json(self.codes_path, {}) if self.codes_path else {}   # location name, lower case -> code

    def learn_locations(self, rows):
        changed = False
        for r in rows:
            name, code = _loc(r.get("location")), r.get("location_code")
            if name and code and self.loc_codes.get(name) != code:
                self.loc_codes[name] = code
                changed = True
        if changed:
            self._save_codes()

    def forget_location(self, name):
        if self.loc_codes.pop(_loc(name), None):
            self._save_codes()

    def _save_codes(self):
        if self.codes_path:
            try:
                save_json(self.codes_path, self.loc_codes)
            except OSError as e:
                log.warning("couldn't save the location codes: %s", e)

    def is_at(self, sp, location):
        """Whether 3DFP has the spool in that location: by the location's code when known, else by its name."""
        code = self.loc_codes.get(_loc(location))
        if code and (sp or {}).get("location_code"):
            return sp["location_code"] == code
        return _loc((sp or {}).get("location")) == _loc(location)

    def load_file(self, path):
        data = load_json(path, {})
        self._set(data.get("data") or [])
        self.as_of = data.get("as_of")

    def start(self, now):
        """The spool list for a new run. When 3DFP can't be read (no requests left, no network), the one saved last."""
        try:
            return self.load_full()
        except (OSError, ValueError) as e:     # URLError and HTTPError are OSErrors
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                raise
            if not self.cache_path or not load_json(self.cache_path, {}).get("as_of"):
                raise
            self.load_file(self.cache_path)
            self.last_refresh, self.behind = now, now + self.CATCH_UP
            log.warning("3DFP can't be read (%s): starting with the %d spools saved last; updates wait", e, len(self.by_code))

    CATCH_UP = 1800

    def catch_up(self, now):
        """After a start without 3DFP: read the changes as soon as that works."""
        if self.behind is not None and now >= self.behind:
            self.behind = now + self.CATCH_UP
            self.refresh_if_stale(now, force=True)

    def load_full(self):
        data = self.api.get("/my/spools")
        self._set(data.get("data") or [])
        self.as_of, self.last_refresh = data.get("as_of"), time.time()
        if self.cache_path:
            save_json(self.cache_path, data)
        log.info("3DFP: %d spools loaded (quota left %s)", len(self.by_code), self.api.remaining)

    def _set(self, rows):
        self.by_code = {r["short_code"]: r for r in rows}
        self.learn_locations(rows)

    def refresh_if_stale(self, now, force=False, low_ok=False):
        """-> True when the list was refreshed just now. low_ok: also when the quota is low."""
        if not self.api or not self.as_of or (not force and now - self.last_refresh < self.cfg["refresh_seconds"]):
            return False
        if self.api.remaining is not None and self.api.remaining < self.cfg["quota_low"] and not low_ok:
            log.warning("3DFP quota low (%s left): not refreshing the spool list", self.api.remaining)
            self.last_refresh = now
            return False
        try:
            data = self.api.get("/my/spools", {"updated_since": self.as_of})
        except Exception as e:
            log.warning("3DFP refresh failed: %s", e)
            self.last_refresh = now
            return False
        for r in data.get("data") or []:
            self.by_code[r["short_code"]] = r
        self.learn_locations(data.get("data") or [])
        for code in data.get("deleted") or []:
            self.by_code.pop(code, None)
        self.as_of, self.last_refresh, self.behind = data.get("as_of") or self.as_of, now, None
        if self.cache_path:
            save_json(self.cache_path, {"data": list(self.by_code.values()), "as_of": self.as_of})
        log.info("3DFP: %d spool changes since last refresh (quota left %s)", len(data.get("data") or []),
                 self.api.remaining)
        return True

    def get(self, code):
        return self.by_code.get(code)

    def at(self, location):
        return [s for s in self.by_code.values() if self.is_at(s, location) and (s.get("remaining_grams") or 0) > 0]

    def all(self):
        return self.by_code.values()

    def apply(self, op, result=None):
        sp = self.by_code.get(op["short_code"])
        if sp and "remaining_grams" in op:
            sp["remaining_grams"] = (result or {}).get("remaining_grams", op["remaining_grams"])
            if result and "location" in result and "location" not in op:   # 3DFP moves an emptied spool to Empty
                sp["location"], sp["location_code"] = result.get("location"), result.get("location_code")
        if sp and "location" in op:
            sp["location"] = (result or {}).get("location") or op["location"]
            sp["location_code"] = (result or {}).get("location_code") or self.loc_codes.get(_loc(op["location"]))
            self.learn_locations([sp])


class LiveWriter:
    """Sends update batches to 3DFP in order. Failed batches wait in outbox.json and are retried."""
    RETRY = [60, 120, 300, 600, 1800]

    def __init__(self, api, data_dir, spools, cfg):
        self.api, self.spools, self.cfg = api, spools, cfg
        self.outbox_path = os.path.join(data_dir, "outbox.json")
        self.sent_path = os.path.join(data_dir, "sent.jsonl")
        self.outbox = load_json(self.outbox_path, [])
        self.review = lambda *a, **k: None   # the engine replaces this
        self.slots = {}                      # the engine's slots
        self.late = bool(self.outbox)        # updates that waited: check them against 3DFP before sending
        self.next_try, self.fails, self.warned = 0, 0, set()
        hold = cfg["holding_location"].strip().lower()
        self.holding_ok = any(spools.is_at(s, hold) for s in spools.all())

    def _save(self):
        save_json(self.outbox_path, self.outbox)

    def _once(self, key, message, now):
        if key not in self.warned:
            self.warned.add(key)
            self.review("sync_problem", None, message, now)

    def send(self, ops, why, now):
        if not ops:
            return
        self.outbox.append({"t": hhmmss(now), "why": why, "ops": ops, "was": {
            op["short_code"]: (self.spools.get(op["short_code"]) or {}).get("location") for op in ops if op.get("location")}})
        self._save()
        log.info("3DFP update queued (%s): %s", why, json.dumps(ops))
        self.flush(now, force=True)

    def _still_right(self, item):
        """An update that waited, without the moves to the holding location that aren't right any more: the spool is back in
        a slot, or it was moved in 3DFP meanwhile."""
        hold, ops = _loc(self.cfg["holding_location"]), []
        loaded = {s.get("occupant") for s in self.slots.values() if s.get("occupant")}
        for op in item["ops"]:
            code = op["short_code"]
            if _loc(op.get("location")) == hold:
                was = (item.get("was") or {}).get(code)
                if not was and item["why"].startswith("unloaded from "):     # saved by an older version
                    was = next((s["location"] for s in self.slots.values() if s["label"] == item["why"][14:]), None)
                now_at = (self.spools.get(code) or {}).get("location")
                if code in loaded or (was and _loc(now_at) != _loc(was)):
                    log.info("3DFP update dropped (%s): %s is %s now", item["why"], code,
                             "in a slot" if code in loaded else "at %s" % now_at)
                    continue
            ops.append(op)
        return dict(item, ops=ops)

    def flush(self, now, force=False):
        while self.outbox and (force or now >= self.next_try):
            item = self.outbox[0]
            try:
                if self.late:
                    self._check_quota()
                    if self.spools.api and self.spools.as_of and not self.spools.refresh_if_stale(now, force=True, low_ok=True):
                        raise Transient("the spool list couldn't be refreshed")
                    self.outbox = [self._still_right(i) for i in self.outbox]
                    self.outbox = [i for i in self.outbox if i["ops"]]
                    self.late = False
                    self._save()
                    continue
                self._deliver(item, now)
            except Transient as e:
                self.late = not str(e).startswith("holding location")     # nothing to check then: save the request
                self.next_try = now + self.RETRY[min(self.fails, len(self.RETRY) - 1)]
                self.fails += 1
                log.warning("3DFP update not sent (%s); %d batch(es) waiting, retry at %s",
                            e, len(self.outbox), hhmmss(self.next_try))
                return
            self.outbox.pop(0)
            self.fails = 0
            self._save()
            force = False

    def _patch(self, ops):
        """Send the updates, naming each location by its 3DFP code when known (a renamed location keeps its code).
        A code 3DFP no longer knows (the location was deleted and made again) is dropped, and the name is sent."""
        wire, coded = [], set()
        for i, op in enumerate(ops):
            code = self.spools.loc_codes.get(_loc(op.get("location"))) if op.get("location") else None
            if code:
                op = dict({k: v for k, v in op.items() if k != "location"}, location_code=code)
                coded.add(i)
            wire.append(op)
        res = self._request(wire)
        stale = [i for i, r in enumerate(res) if i in coded and (r.get("error") or {}).get("code") == "invalid_location"]
        if stale:
            for i in stale:
                self.spools.forget_location(ops[i]["location"])
            for i, r in zip(stale, self._request([ops[i] for i in stale])):
                res[i] = r
        return res

    def _check_quota(self):
        if self.api.remaining is not None and self.api.remaining < self.cfg.get("quota_stop", 50):
            raise Transient("monthly quota nearly used (%s left)" % self.api.remaining)

    def _request(self, ops):
        self._check_quota()
        try:
            return (self.api.patch("/my/spools", ops) or {}).get("data") or []
        except urllib.error.HTTPError as e:
            if e.code == 400:   # the batch itself was rejected: don't retry it forever
                body = e.read().decode("utf-8", "replace")[:300]
                return [{"short_code": op["short_code"], "error": {"code": "invalid_request", "message": body}}
                        for op in ops]
            raise Transient("HTTP %d" % e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Transient(str(e))

    def _deliver(self, item, now):
        ops = item["ops"]
        hold = self.cfg["holding_location"].strip().lower()
        if not self.holding_ok and any((op.get("location") or "").strip().lower() == hold for op in ops):
            first = [op for op in ops if (op.get("location") or "").strip().lower() == hold]
            res = self._patch(first)
            if any((r.get("error") or {}).get("code") == "invalid_location" for r in res):
                append_jsonl(self.sent_path, {"t": hhmmss(now), "why": item["why"] + " (holding check)",
                                              "ops": first, "results": res})
                self._once("holding", "3DFP has no location named '%s'. Create it in My Locations (no capacity "
                           "limit); updates are waiting and will be retried." % self.cfg["holding_location"], now)
                raise Transient("holding location '%s' missing" % self.cfg["holding_location"])
            self.holding_ok = True
            self._results(first, res, item, now)
            ops = [op for op in ops if op not in first]
            if not ops:
                return
        self._results(ops, self._patch(ops), item, now)

    def _results(self, ops, res, item, now):
        append_jsonl(self.sent_path, {"t": hhmmss(now), "why": item["why"], "ops": ops, "results": res})
        retry = []
        for op, r in zip(ops, res):
            err = r.get("error")
            if not err:
                self.spools.apply(op, r)
                log.info("3DFP updated: %s -> %s", op["short_code"], r.get("location", op.get("location")))
                continue
            code, msg = err.get("code"), err.get("message")
            occupant = (err.get("details") or {}).get("occupant_short_code")
            # only a printer slot is cleared for the new spool: a shelf that is full stays as it is
            if code == "location_conflict" and not item.get("retried") and (
                    occupant or _loc(op.get("location")).startswith("printer:")):
                retry.append((op, occupant))
            elif code == "invalid_location":
                self._once("loc:" + str(op.get("location")), "3DFP has no location named '%s' (needed for %s). "
                           "Create it in My Locations." % (op.get("location"), op["short_code"]), now)
            else:
                self.review("sync_problem", None, "3DFP refused the update for %s (%s): %s %s"
                            % (op["short_code"], json.dumps(op), code, msg), now, spool=op["short_code"])
        if retry:
            item["retried"] = True
            if any(not occupant for _op, occupant in retry):   # 3DFP didn't say which spool is there: look it up
                self.spools.refresh_if_stale(now, force=True)
            extra, held, placing = [], set(), {op["short_code"] for op, _occupant in retry}
            for op, occupant in retry:
                there = [occupant] if occupant else [q["short_code"] for q in self.spools.at(op["location"])
                                                     if q["short_code"] not in placing]
                for c in there:
                    if c in held or c == op["short_code"]:
                        continue
                    extra.append({"short_code": c, "location": self.cfg["holding_location"]})
                    held.add(c)
                    if c in placing:   # two spools swapping slots: it only waits there until its own slot is free
                        continue
                    q = self.spools.get(c)
                    self.review("replaced", None, "3DFP showed %s in %s, which the printer now uses for %s; "
                                "moved to %s." % (describe(q) if q else c, op["location"], op["short_code"],
                                                  self.cfg["holding_location"]), now, spool=c)
            ops = extra + [op for op, _occupant in retry]
            self._results(ops, self._patch(ops), item, now)


class DryRunWriter:
    def __init__(self, data_dir, spools, out=None):
        self.path, self.spools, self.out = os.path.join(data_dir, "dryrun.jsonl"), spools, out

    def send(self, ops, why, now):
        if not ops:
            return
        append_jsonl(self.path, {"t": hhmmss(now), "why": why, "ops": ops})
        log.info("WOULD SEND to 3DFP (%s):", why)
        for op in ops:
            log.info("    %s", json.dumps(op))
            self.spools.apply(op)
        if self.out is not None:
            self.out.append({"why": why, "ops": ops})


class SpoolCreator:
    """Adds a Bambu RFID spool that 3DFP doesn't have: finds its filament in the 3DFP catalog by the AMS's
    filament code and colour, then creates the spool with its tag and the AMS fill level. 2-4 requests."""
    BRAND = "bambu-lab"

    def __init__(self, api, spools, cfg, data_dir, dry_run=True):
        self.api, self.spools, self.cfg, self.dry_run = api, spools, cfg, dry_run
        self.path = os.path.join(data_dir, "dryrun.jsonl" if dry_run else "sent.jsonl")
        self.cache = {}   # "idx|COLOR|sub" -> catalog row, so a re-read tag doesn't search again
        self.enabled = lambda: True   # `run` sets this to the Orca plugin's toggle

    def off_reason(self):
        try:
            on = self.enabled()
        except Exception as e:   # an unreadable settings file doesn't stop the service
            log.warning("couldn't read the plugin's add-spools setting: %s", e)
            on = True
        return "" if on else "turned off in the 3DFP plugin's settings"

    def _search(self, params, pages=1):
        rows = []
        for page in range(1, pages + 1):
            d = self.api.get("/filaments", dict(params, page=page, limit=50))
            rows += d.get("data") or []
            if len(d.get("data") or []) < 50:
                break
        return rows

    def find_filament(self, iv):
        """The catalog filament for an RFID tray, or (None, why)."""
        key = "%s|%s|%s" % (iv["idx"], iv["color"], iv["sub"])
        if key in self.cache:
            return self.cache[key], None
        want = "#" + iv["color"]
        max_de = self.cfg["rfid_max_dE"]

        def hits(rows):
            out = [(match.dE(want, r.get("rgb")), r) for r in rows
                   if r.get("brand_key") == self.BRAND and r.get("bambu_filament_id") == iv["idx"]]
            return [h for h in out if h[0] <= max_de]

        found = hits(self._search({"q": iv["color"], "brand": self.BRAND}))   # exact colour code first
        if not found and iv["sub"]:
            found = hits(self._search({"q": iv["sub"], "brand": self.BRAND}, pages=3))   # the product line
        if not found:
            return None, "no %s %s filament near #%s in the 3DFP catalog" % (iv["sub"] or iv["type"], iv["idx"],
                                                                               iv["color"])
        sub = iv["sub"].upper()
        named = [h for h in found if h[1].get("material_type") and h[1]["material_type"].upper() in sub]
        found = sorted(named or found, key=lambda h: (round(h[0], 1), bool(h[1].get("discontinued"))))
        if len(found) > 1 and (round(found[0][0], 1), bool(found[0][1].get("discontinued"))) == \
                (round(found[1][0], 1), bool(found[1][1].get("discontinued"))):
            return None, "the 3DFP catalog has several matches: %s" % ", ".join(
                "%s %s (id %s)" % (h[1].get("material_type") or "", h[1].get("color"), h[1]["id"]) for h in found[:4])
        self.cache[key] = found[0][1]
        return found[0][1], None

    def create(self, slot, iv, t, in_use, now):
        """Create the spool in 3DFP (no location: the engine moves it into the slot). Returns (code, how) or (None, why)."""
        if not (iv["tag"] and iv["idx"] and iv["color"]):
            return None, "not a Bambu RFID spool"
        if len(t.get("cols") or []) > 1:
            return None, "multi-colour spool"
        if self.api is None:
            return None, "no 3DFP connection"
        if self.api.remaining is not None and self.api.remaining < self.cfg["quota_low"]:
            return None, "3DFP quota low (%s left)" % self.api.remaining
        try:
            row, why = self.find_filament(iv)
        except Exception as e:
            return None, "catalog search failed (%s)" % e
        if not row:
            return None, why
        name = "%s %s %s %s" % (row.get("brand_name"), row.get("material"), row.get("material_type") or "",
                                row.get("color"))
        name = " ".join(name.split())
        owned = [sp for sp in self.spools.all() if sp.get("filament_id") == row["id"]
                 and (sp.get("remaining_grams") or 0) > 0 and sp["short_code"] not in in_use]
        if owned:
            return None, "it looks like %s (id %s), and you already have %s of that in 3DFP" % (
                name, row["id"], ", ".join(describe(sp) for sp in owned[:3]))
        body = {"filament_id": row["id"], "bambu_tag_id": iv["tag"],
                "notes": "Added by 3DFP AMS sync from the RFID tag read in %s on %s"
                         % (slot["label"], time.strftime("%Y-%m-%d", time.localtime(now)))}
        if iv.get("uuid"):
            body["bambu_spool_id"] = iv["uuid"]
        rem = t.get("remain")
        try:
            tw = float(t.get("tray_weight") or 0)
        except (TypeError, ValueError):
            tw = 0
        if isinstance(rem, int) and rem >= 0 and tw > 0:
            body["remaining_grams"] = int(round(rem / 100.0 * tw))
            if body["remaining_grams"] <= 0:
                return None, "the AMS reports it as empty"
        if self.dry_run:
            code = "DRY" + iv["tag"][:6]
            sp = {"short_code": code, "brand_name": row.get("brand_name"), "material": row.get("material"),
                  "material_type": row.get("material_type"), "color": row.get("color"), "rgb": row.get("rgb"),
                  "remaining_grams": body.get("remaining_grams", row.get("nominal_weight") or 1000),
                  "location": None, "filament_id": row["id"], "bambu_filament_id": row.get("bambu_filament_id")}
            append_jsonl(self.path, {"t": hhmmss(now), "why": "%s: new spool" % slot["label"], "post": body})
            log.info("WOULD CREATE in 3DFP: %s", json.dumps(body))
        else:
            try:
                r = self.api.post("/my/spools", body) or {}
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")[:300]
                append_jsonl(self.path, {"t": hhmmss(now), "why": "%s: new spool" % slot["label"], "post": body,
                                         "error": "HTTP %d %s" % (e.code, msg)})
                return None, "3DFP refused the new spool (HTTP %d %s)" % (e.code, msg)
            except (urllib.error.URLError, OSError, ValueError) as e:
                return None, "3DFP unreachable (%s)" % e
            append_jsonl(self.path, {"t": hhmmss(now), "why": "%s: new spool" % slot["label"], "post": body,
                                     "result": r})
            sp = r.get("spool")
            if not r.get("created") or not sp:
                return None, "3DFP didn't create it: %s" % json.dumps(r)[:200]
            code = sp["short_code"]
        # the shape /my/spools lists, so the rest of the engine sees it like any other spool
        self.spools.by_code[code] = {
            "short_code": code, "brand": sp.get("brand_name"), "material": sp.get("material"),
            "material_type": sp.get("material_type"), "color": sp.get("color"), "rgb": sp.get("rgb"),
            "remaining_grams": sp.get("remaining_grams"), "location": sp.get("location"),
            "location_code": sp.get("location_code"), "filament_id": sp.get("filament_id"), "bambu_filament_id": sp.get("bambu_filament_id")}
        return code, "new spool added to 3DFP (%s, %s g)" % (name, self.spools.by_code[code]["remaining_grams"])


class Notifier:
    PS = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
          "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
          "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
          "$x=$t.GetElementsByTagName('text');$x.Item(0).AppendChild($t.CreateTextNode($env:T1))|Out-Null;"
          "$x.Item(1).AppendChild($t.CreateTextNode($env:T2))|Out-Null;"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
          "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
          ".Show([Windows.UI.Notifications.ToastNotification]::new($t))")

    def __init__(self, enabled):
        self.enabled = enabled

    def __call__(self, title, body):
        if not self.enabled:
            return
        try:
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", self.PS],
                             env=dict(os.environ, T1=title[:120], T2=body[:250]),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            log.warning("notification failed: %s", e)


# =============================================================================== engine
# Bambu Studio's generic filaments: material -> filament code, lowest and highest nozzle temperature
GENERIC = {"PLA": ("GFL99", 190, 240), "PLA-CF": ("GFL98", 190, 240), "PETG": ("GFG99", 220, 270),
           "PETG-CF": ("GFG98", 240, 270), "ABS": ("GFB99", 240, 280), "ASA": ("GFB98", 240, 280), "TPU": ("GFU99", 200, 250),
           "PC": ("GFC99", 260, 290), "PA": ("GFN99", 240, 280), "PA-CF": ("GFN98", 260, 300), "PVA": ("GFS99", 190, 240)}
IDLE = ("IDLE", "FINISH", "FAILED")   # gcode_state when nothing is printing


def filament_setting(sp, ams_id, slot_id):
    """The printer's own command for "this slot holds that filament", for a 3DFP spool; None when its material or colour can't
    be told for certain (support filament, a fibre other than CF, no colour)."""
    mat, kind = (sp.get("material") or "").upper().strip(), (sp.get("material_type") or "").upper()
    if re.search(r"SUPPORT|\bGF\b|GLASS|ARAMID|\bAF\b", kind):
        return None
    if re.search(r"\bCF\b|CARBON", kind) and not mat.endswith("-CF"):
        mat += "-CF"
    m = re.match(r"\s*#([0-9A-Fa-f]{6})\s*$", sp.get("rgb") or "")
    if mat not in GENERIC or not m:
        return None
    idx, low, high = GENERIC[mat]
    return {"command": "ams_filament_setting", "ams_id": ams_id, "slot_id": slot_id, "tray_id": slot_id, "tray_info_idx": idx,
            "setting_id": "", "tray_type": mat, "tray_color": m.group(1).upper() + "FF", "nozzle_temp_min": low,
            "nozzle_temp_max": high}


class PrinterView:
    def __init__(self, name):
        self.name, self.ready, self.seen, self.job = name, False, 0, ""
        self.bits = {"tray_exist_bits": 0, "tray_read_done_bits": 0, "tray_reading_bits": 0}
        self.units, self.trays, self.ext = {}, {}, {}


class Engine:
    def __init__(self, cfg, spools, writer, notifier, data_dir, dry_run=True, fresh=False):
        self.cfg, self.spools, self.writer, self.notify = cfg, spools, writer, notifier
        self.data, self.dry_run = data_dir, dry_run
        if hasattr(writer, "review"):
            writer.review = self.review
        self.state_path = os.path.join(data_dir, "state.json")
        self.review_path = os.path.join(data_dir, "review.jsonl")
        self.inbox_path = os.path.join(data_dir, "inbox.jsonl")
        st = None if fresh else load_json(self.state_path, None)
        self.first_run = st is None
        st = st or {}
        self.slots = st.get("slots", {})
        writer.slots = self.slots
        self.tags = st.get("tags", {})          # RFID tag_uid, and tray_uuid -> short code
        self.learned = st.get("learned", {})    # "idx|COLOR" -> short code (from your review answers)
        self.review_seq = max(st.get("review_seq", 0), max((i["id"] for i in load_reviews(self.review_path)), default=0))
        self.inbox_offset = st.get("inbox_offset", 0)
        self.printers = {}
        self.setters = {}        # printer name -> function that sends it a command (`run` fills it, for "set_filament" printers)
        self.asked = {}          # printer name -> the slot whose filament was just set there, until the printer answers
        self.reconcile = []
        self.dirty = False
        self.reviews_out = None  # list to collect review items (replay/tests)
        self.prints = PrintTracker(self, None)   # follows prints for spool changes (`run` gives it the plugin's folder)
        self._rechecks = {}      # slot label -> (checks done, time of the last one), for slots with an unknown spool
        self._looked_at = 0      # the spool list's refresh time when 3DFP was last checked for those slots
        self.creator = None      # SpoolCreator: adds unknown Bambu RFID spools to 3DFP (set by `run`)

    # ---------------------------------------------------------------- persistence
    def save(self):
        if self.dirty:
            save_json(self.state_path, {"slots": self.slots, "tags": self.tags, "learned": self.learned,
                                        "review_seq": self.review_seq, "inbox_offset": self.inbox_offset})
            self.dirty = False

    def close_review(self, item_id, how, now):
        append_jsonl(self.review_path, {"close": item_id, "t": hhmmss(now), "how": how})
        log.info("review #%s closed: %s", item_id, how)

    def process_inbox(self, now):
        """Answers from `sync.py review answer/close`, written to inbox.jsonl while the service runs."""
        try:
            with open(self.inbox_path, encoding="utf-8") as f:
                f.seek(self.inbox_offset)
                lines = f.read()
                self.inbox_offset = f.tell()
        except FileNotFoundError:
            return
        if not lines.strip():
            return
        self.dirty = True
        items = {i["id"]: i for i in load_reviews(self.review_path)}
        for line in lines.splitlines():
            try:
                a = json.loads(line)
            except ValueError:
                continue
            if a.get("action") == "assign":
                self._assign_slot(a.get("slot") or "", str(a.get("value") or "").strip(), now)
                continue
            item = items.get(a.get("id"))
            if not item or not item.get("open"):
                log.warning("inbox: review #%s is not open", a.get("id"))
                continue
            if a.get("action") == "close":
                self.close_review(item["id"], "closed by you", now)
            elif a.get("action") == "answer":
                self._answer(item, str(a.get("value") or "").strip(), now)

    def _assign_slot(self, label, code, now):
        """`sync.py assign SLOT CODE`: you say which spool is in a loaded slot (its RFID tag is learned)."""
        s = next((x for x in self.slots.values() if x["label"].lower() == label.lower()), None)
        if not s or not self.spools.get(code):
            log.warning("assign: unknown slot '%s' or spool '%s'", label, code)
            return
        if s["state"] != "OCCUPIED":
            log.warning("assign: %s is %s, not loaded; nothing done", s["label"], s["state"])
            return
        self._assign(s, code, s["values"] or {}, "assigned by you", now, learn_tag=True)
        self._close_question(s, "assigned %s" % code, now)

    def _close_question(self, s, how, now):
        """A pending "which spool is this?" for that slot is answered."""
        for i in load_reviews(self.review_path):
            if i.get("open") and i["kind"] == "unknown_spool" and i.get("slot") == s["label"]:
                self.close_review(i["id"], how, now)

    def _set_in_3dfp(self, s, iv, cands, exclude=(), never_set=False):
        """The spool you put in this slot in 3DFP yourself: the only one there. A tagged spool has to match what the printer
        reports, one set by hand its material. never_set: the printer only restored old settings, or has none, so there's
        nothing to match (2026-12-25: a spool set in 3DFP went to To Review because the printer had no filament set)."""
        if self.spools.behind is not None:     # an old saved list doesn't say what you set since (2026-12-31, H2C C-3)
            return None
        there = self.spools.at(s["location"])
        if len(there) != 1 or there[0]["short_code"] in exclude:
            return None
        code, mat = there[0]["short_code"], (there[0].get("material") or "").upper()
        if iv.get("tag"):
            return code if code in {c[1]["short_code"] for c in cands} else None
        return code if never_set or not iv.get("type") or not mat or mat.startswith(iv["type"]) else None

    def set_filaments(self):
        """A spool without a tag that you put in a slot in 3DFP: set its material and colour on the printer too, once nothing is
        printing. OrcaSlicer takes a slot's colour from there, and picks the AMS slot by it. Only for the printers in setters."""
        for key, s in self.slots.items():
            code = s.get("to_set")
            if not code:
                continue
            printer, _kind, *ids = key.split("|")
            pv, iv, sp = self.printers.get(printer), s.get("values") or ident({}), self.spools.get(code)
            if s["state"] != "OCCUPIED" or s.get("occupant") != code or printer not in self.setters or iv.get("tag") or not sp:
                s["to_set"] = None
            elif pv and pv.ready and pv.job in IDLE:
                s["to_set"] = None
                msg = filament_setting(sp, int(ids[0]), int(ids[1]))
                if iv.get("type") and self._fits(iv, sp, self.cfg["hand_max_dE"]):
                    continue
                if not msg:
                    log.info("%s: %s can't be set on the printer from here; set it on its screen", s["label"], describe(sp))
                    continue
                log.info("%s: setting %s #%s on the printer", s["label"], msg["tray_type"], msg["tray_color"][:6])
                self.asked[printer] = key
                self.setters[printer](msg)
                self.dirty = True

    def _from_3dfp(self, s, code):
        if s["kind"] == "ams" and s["label"].split(" AMS ")[0] in self.setters:
            s["to_set"] = code

    def check_unknown(self, now):
        """Slots whose spool wasn't identified: take the one you set there in 3DFP since. The list is refreshed for that at
        growing intervals (recheck_minutes), because every refresh is an API request."""
        unknown = [s for s in self.slots.values() if s["state"] == "OCCUPIED" and not s.get("occupant") and s.get("values")]
        labels = {s["label"] for s in unknown}
        self._rechecks = {k: v for k, v in self._rechecks.items() if k in labels}
        steps, due = self.cfg.get("recheck_minutes") or [], False
        for k in labels:
            n, t = self._rechecks.setdefault(k, (0, now))
            if n < len(steps) and now - t >= steps[n] * 60:
                self._rechecks[k] = (n + 1, now)
                due = True
        if due:
            self.spools.refresh_if_stale(now, force=True)
        if not unknown or self.spools.last_refresh <= self._looked_at:
            return
        self._looked_at = self.spools.last_refresh
        for s in unknown:
            iv = s["values"]
            cands = self._candidates(iv, True, s) if iv.get("tag") else []
            code = self._set_in_3dfp(s, iv, cands, never_set=True)
            if code:
                self._assign(s, code, iv, "set in 3DFP", now, learn_tag=True)
                self._from_3dfp(s, code)
                self._close_question(s, "set in 3DFP: %s" % code, now)

    def _answer(self, item, value, now):
        if item["kind"] == "unknown_spool":
            s = next((x for x in self.slots.values() if x["label"] == item["slot"]), None)
            sp = self.spools.get(value)
            if not s or not sp:
                log.warning("review #%s: unknown slot or spool '%s'", item["id"], value)
                return
            if s["state"] != "OCCUPIED" or s.get("occupant"):
                self.close_review(item["id"], "slot changed since; answer ignored", now)
                return
            self._assign(s, value, s["values"] or {}, "your answer to review #%d" % item["id"], now,
                         learn_tag=True)
            self.close_review(item["id"], "answered: %s" % value, now)
        elif item.get("spool"):  # replaced / unloaded / conflict: the answer is where the spool now lives
            self._send([{"short_code": item["spool"], "location": value}], "review #%d answer" % item["id"], now)
            self.close_review(item["id"], "moved %s to %s" % (item["spool"], value), now)
        else:
            self.close_review(item["id"], "acknowledged", now)

    def close_settled(self, now):
        """Items about a spool sent to the holding location close once it has left it (you shelved it)."""
        hold = self.cfg["holding_location"].strip().lower()
        for i in load_reviews(self.review_path):
            if i.get("open") and i["kind"] in ("replaced", "unloaded") and i.get("spool"):
                sp = self.spools.get(i["spool"])
                if sp and not self.spools.is_at(sp, hold):
                    self.close_review(i["id"], "%s is now at %s" % (i["spool"], sp.get("location")), now)

    def review(self, kind, slot, message, now, spool=None, candidates=None, suggest=None):
        self.review_seq += 1
        item = {"id": self.review_seq, "t": hhmmss(now), "kind": kind, "slot": slot["label"] if slot else None,
                "message": message, "spool": spool, "candidates": candidates or [], "suggest": suggest,
                "dry_run": self.dry_run, "open": True}
        append_jsonl(self.review_path, item)
        if self.reviews_out is not None:
            self.reviews_out.append(item)
        log.info("REVIEW #%d [%s] %s", item["id"], kind, message)
        self.notify(("[dry run] " if self.dry_run else "") + "3DFP sync: " + (slot["label"] if slot else "review"),
                    message)
        self.dirty = True

    # ---------------------------------------------------------------- slots
    def _slot_keys(self, pv):
        keys = []
        for uid in sorted(pv.units):
            for n in range(pv.units[uid]):
                keys.append(("ams", uid, n))
        ext_cfg = (self.cfg.get("external_locations") or {}).get(pv.name) or {}
        for eid in sorted(pv.ext):
            if str(eid) in ext_cfg:
                keys.append(("ext", eid, None))
        return keys

    def _key(self, pv, kind, a, b):
        return "%s|%s|%s" % (pv.name, kind, a if kind == "ext" else "%d|%d" % (a, b))

    def _new_slot(self, pv, kind, a, b):
        if kind == "ams":
            label = "%s AMS %s-%d" % (pv.name, unit_label(a), b + 1)
            loc = "Printer: %s, AMS: %s-%d" % (pv.name, unit_label(a), b + 1)
        else:
            label = "%s External %s" % (pv.name, a)
            loc = self.cfg["external_locations"][pv.name][str(a)]
        return {"label": label, "location": loc, "kind": kind, "state": "EMPTY", "occupant": None,
                "confirmed": False, "values": None, "departing": None, "t_insert": None, "t_done": None,
                "t_await": None, "pending_setting": None}

    def _current(self, pv, kind, a, b):
        if kind == "ext":
            t = pv.ext.get(a) or {}
            return bool(t.get("tray_type")), False, True, t
        bit = exist_bit(a, b)
        present = bool(pv.bits["tray_exist_bits"] >> bit & 1)
        reading = bool(pv.bits["tray_reading_bits"] >> bit & 1)
        done = bool(pv.bits["tray_read_done_bits"] >> bit & 1)
        return present, reading, done, pv.trays.get((a, b)) or {}

    # ---------------------------------------------------------------- input
    def on_message(self, printer, msg, now):
        pr = msg.get("print") if isinstance(msg, dict) else None
        if not isinstance(pr, dict):
            return
        pv = self.printers.setdefault(printer, PrinterView(printer))
        pv.seen = now
        if pr.get("gcode_state"):
            pv.job = str(pr["gcode_state"]).upper()
        if pr.get("command") == "ams_filament_setting" and str(pr.get("result", "success")).lower() != "success":
            if printer in self.setters and self.asked.pop(printer, None):
                del self.setters[printer]   # not again until the next start
                self.review("not_set", None, "%s refused to set a slot's filament (%s). Turn on Developer Mode on the printer and "
                            "restart this service, or set the slot on its screen." % (printer, pr.get("reason")), now)
            return
        if pr.get("command") == "ams_filament_setting" and str(pr.get("result", "success")).lower() == "success":
            self.asked.pop(printer, None)
            if pv.ready:
                self._on_setting(pv, pr, now)
            return
        ams = pr.get("ams")
        full = False
        if isinstance(ams, dict) and isinstance(ams.get("ams"), list) and "tray_exist_bits" in ams:
            full = True
            for k in pv.bits:
                if k in ams:
                    pv.bits[k] = int(str(ams[k]), 16)
            listed = set()
            for u in ams["ams"]:
                uid = int(u.get("id"))
                pv.units[uid] = 1 if uid >= 128 else 4
                for t in u.get("tray") or []:
                    key = (uid, int(t.get("id")))
                    listed.add(key)
                    pv.trays.setdefault(key, {}).update(t)
            # a full status lists every loaded slot: forget the rest, so a pulled spool's values can't be
            # mistaken for the next spool's while the printer is still reading it
            for key in [k for k in pv.trays if k not in listed]:
                del pv.trays[key]
        ext = pr.get("vir_slot")
        if isinstance(pr.get("vt_tray"), dict):
            ext = [pr["vt_tray"]]
        for t in ext or []:
            if isinstance(t, dict) and "id" in t:
                pv.ext.setdefault(int(t["id"]), {}).update(t)
        if not full:
            return
        if not pv.ready:
            pv.ready = True
            self._on_ready(pv, now)
        self.prints.on_status(pv, pr, now)
        self.step_printer(pv, now)

    def tick(self, now):
        for pv in self.printers.values():
            if pv.ready:
                self.step_printer(pv, now)
        self.process_inbox(now)
        if hasattr(self.writer, "flush"):
            self.writer.flush(now)
        self.prints.tick(now)
        if not self.dry_run and self.spools.last_refresh > getattr(self, "_settled_at", 0):
            self._settled_at = self.spools.last_refresh
            self.close_settled(now)
        self.check_unknown(now)
        self.set_filaments()
        self.save()

    # ---------------------------------------------------------------- first status / first run
    def _on_ready(self, pv, now):
        new = 0
        for kind, a, b in self._slot_keys(pv):
            key = self._key(pv, kind, a, b)
            if key in self.slots:
                continue
            s = self._new_slot(pv, kind, a, b)
            present, _, _, t = self._current(pv, kind, a, b)
            iv = ident(t)
            there = self.spools.at(s["location"])
            occ = there[0]["short_code"] if there else None
            s.update(state="OCCUPIED" if present else "EMPTY", occupant=occ if present else None,
                     values=iv if present else None)
            fits = bool(present and there and self._fits(iv, there[0]))
            s["confirmed"] = fits
            if not present and there:
                s["departing"] = None
                self.reconcile.append({"slot": s["label"], "printer": "empty", "threedfp": describe(there[0]),
                                       "suggest": "%s -> %s" % (there[0]["short_code"], self.cfg["holding_location"])})
            elif present and not fits:
                self.reconcile.append({"slot": s["label"],
                                       "printer": "%s %s #%s %s" % (iv["type"], iv["sub"] or iv["idx"], iv["color"],
                                                                    "RFID" if iv["tag"] else "set by hand"),
                                       "threedfp": describe(there[0]) if there else "nothing"})
            self.slots[key] = s
            new += 1
        if new:
            self.dirty = True
            log.info("%s: %d slots added to the sync state%s", pv.name, new,
                     " (%d disagree with 3DFP: see reconcile.json)" % len(self.reconcile) if self.reconcile else "")
            if self.reconcile:
                path = os.path.join(self.data, "reconcile.json")
                old = [r for r in load_json(path, []) if r["slot"] not in {x["slot"] for x in self.reconcile}]
                save_json(path, old + self.reconcile)
                self.reconcile = []

    def _fits(self, iv, sp, max_de=12.0):
        mat = (sp.get("material") or "").upper()
        if iv["type"] and mat and not (mat == iv["type"] or mat.startswith(iv["type"])):
            return False
        return match.dE("#" + iv["color"], sp.get("rgb")) < max_de

    # ---------------------------------------------------------------- per-slot state machine
    def step_printer(self, pv, now):
        for kind, a, b in self._slot_keys(pv):
            key = self._key(pv, kind, a, b)
            s = self.slots.get(key)
            if s is None:
                continue
            self._step(pv, s, kind, a, b, now)

    def _step(self, pv, s, kind, a, b, now):
        d = s.get("departing")
        # a slot still identifying its new spool may turn out to hold the same one: its departure waits
        if d and now >= d["deadline"] and s["state"] not in ("READING", "AWAITING"):
            s["departing"] = None
            self.dirty = True
            if d.get("code") and "ran_out" in d:
                self._send(self._leave(d), "ran out in %s" % s["label"], now)
            elif d.get("code"):
                sp = self.spools.get(d["code"])
                self._send([self._to_holding(d["code"])], "unloaded from %s" % s["label"], now)
                self.review("unloaded", s, "%s was unloaded from %s and not seen in another slot; moved to %s."
                            % (describe(sp), s["label"], self.cfg["holding_location"]), now, spool=d["code"])
        present, reading, done, t = self._current(pv, kind, a, b)
        iv = ident(t)
        st = s["state"]
        if kind == "ext":
            self._step_ext(s, present, iv, t, now)
            return
        if not present:
            if st != "EMPTY":
                self._pull(s, now)
            return
        if st == "EMPTY":
            s.update(state="READING", t_insert=now, t_done=None)
            self.dirty = True
            log.info("%s: spool inserted, waiting for the RFID read", s["label"])
            st = "READING"
        if st == "READING":
            listed = kind == "ams" and (a, b) in pv.trays  # the printer reports the slot again only once it's read
            if s["t_done"] is None and ((done and not reading and listed and now - s["t_insert"] >= 2)
                                        or now - s["t_insert"] > 90):
                s["t_done"] = now
            if s["t_done"] is None:
                return
            if iv["tag"]:
                rem = t.get("remain")
                if (isinstance(rem, int) and rem >= 0) or now - s["t_done"] > self.cfg["remain_wait_seconds"]:
                    self._resolve_rfid(s, iv, t, now)
            else:
                s.update(state="AWAITING", t_await=now + self.cfg["confirm_seconds"], values=iv)
                self.dirty = True
                log.info("%s: no RFID tag; printer restored %s %s #%s. Waiting up to %ds for you to set it.",
                         s["label"], iv["type"], iv["idx"], iv["color"], self.cfg["confirm_seconds"])
                if s.get("pending_setting"):
                    self._resolve_hand(s, ident(s.pop("pending_setting")), now, "set on the printer")
            return
        if st == "AWAITING":
            if not same_settings(iv, s["values"]):
                self._resolve_hand(s, iv, now, "settings changed")
            elif now >= s["t_await"]:
                self._await_timeout(s, iv, now)
            return
        if st == "OCCUPIED" and s["values"] is not None and (iv["type"] or iv["tag"]):
            if iv["tag"] and iv["tag"] != s["values"].get("tag") and same_rfid(iv, s["values"]):
                log.info("%s: the same spool, read from its other side (tag %s)", s["label"], iv["tag"])
                s["values"] = iv
                if s.get("occupant") and s.get("confirmed"):
                    self.tags[iv["tag"]] = s["occupant"]
                self.dirty = True
            elif iv["tag"] and iv["tag"] != s["values"].get("tag"):
                # a different tag without a pull in between: treat as a swap and wait for the fill level as usual
                log.info("%s: RFID tag changed in place", s["label"])
                self._pull(s, now)
                s.update(state="READING", t_insert=now - 2, t_done=now)
            elif not iv["tag"] and not s["values"].get("tag") and not same_settings(iv, s["values"]):
                # right after an on-screen setting, reports can still carry the old values for a moment
                if now - (s.get("t_set") or 0) >= 20:
                    self._resolve_hand(s, iv, now, "slot edited")

    def _step_ext(self, s, present, iv, t, now):
        if present and not same_settings(iv, s.get("values")):
            self._resolve_hand(s, iv, now, "external spool set")
        elif not present and s["state"] == "OCCUPIED":
            self._pull(s, now)

    def _pull(self, s, now):
        if s["state"] == "OCCUPIED":
            if s.get("departing") and s["departing"].get("code"):  # an earlier pull still pending
                self._send(self._leave(s["departing"]), "unloaded from %s" % s["label"], now)
            s["departing"] = {"code": s.get("occupant"), "deadline": now + self.cfg["grace_seconds"],
                              "values": s.get("values"), "confirmed": s.get("confirmed")}
            left = self.prints.pulled(s, now)
            if left is not None:   # it ran out during a print: it's empty, so it doesn't go to the holding location
                s["departing"]["ran_out"] = left
            else:
                log.info("%s: pulled (%s); %ds before it goes to %s", s["label"],
                         describe(self.spools.get(s["occupant"])) if s.get("occupant") else "spool not identified",
                         self.cfg["grace_seconds"], self.cfg["holding_location"])
        else:
            self.prints.pulled(s, now)
            log.info("%s: pulled again before it was identified", s["label"])
        s.update(state="EMPTY", occupant=None, confirmed=False, t_insert=None, t_done=None, t_await=None,
                 pending_setting=None)
        self.dirty = True

    def _on_setting(self, pv, pr, now):
        try:
            ams_id, slot_id = int(pr.get("ams_id")), int(pr.get("slot_id", pr.get("tray_id")))
        except (TypeError, ValueError):
            return
        if ams_id >= 254:
            return  # external holders are handled from their reported settings
        s = self.slots.get(self._key(pv, "ams", ams_id, slot_id))
        if not s:
            return
        vals = ident({"tray_info_idx": pr.get("tray_info_idx"), "tray_type": pr.get("tray_type"),
                      "tray_color": pr.get("tray_color")})
        log.info("%s: set on the printer: %s %s #%s", s["label"], vals["type"], vals["idx"], vals["color"])
        s["t_set"] = now
        if s["state"] == "AWAITING":
            self._resolve_hand(s, vals, now, "set on the printer")
        elif s["state"] == "READING":
            s["pending_setting"] = {"tray_info_idx": vals["idx"], "tray_type": vals["type"], "tray_color": vals["color"]}
        elif s["state"] == "OCCUPIED" and not (s["values"] or {}).get("tag") and not same_settings(vals, s["values"]):
            self._resolve_hand(s, vals, now, "slot edited")

    # ---------------------------------------------------------------- identification
    def _in_use(self, exclude):
        return {x["occupant"] for x in self.slots.values()
                if x is not exclude and x["state"] == "OCCUPIED" and x.get("occupant")}

    def _candidates(self, iv, rfid, slot):
        in_use = self._in_use(slot)
        max_de = self.cfg["rfid_max_dE"] if rfid else self.cfg["hand_max_dE"]
        out = []
        for sp in self.spools.all():
            if (sp.get("remaining_grams") or 0) <= 0 or sp["short_code"] in in_use:
                continue
            if rfid and iv.get("uuid") and self._uuid(sp) not in ("", iv["uuid"].upper()):
                continue   # 3DFP knows this spool by another RFID spool ID
            mat = (sp.get("material") or "").upper()
            if iv["type"] and mat and not (mat == iv["type"] or mat.startswith(iv["type"])):
                continue
            de = match.dE("#" + iv["color"], sp.get("rgb"))
            if de <= max_de:
                out.append((de, sp))
        if rfid:
            sub = iv["sub"].upper()
            narrowed = [c for c in out if c[1].get("material_type") and c[1]["material_type"].upper() in sub]
            out = narrowed or out
            fid = [c for c in out if c[1].get("bambu_filament_id") == iv["idx"]]
            out = fid or out
        elif out and iv["idx"]:
            # a hand-set slot's filament code (e.g. GFA01 = Bambu PLA Matte) narrows the list when it matches
            # spools at least about as well by colour; third-party spools set as a generic Bambu type are kept
            fid = [c for c in out if c[1].get("bambu_filament_id") == iv["idx"]]
            if fid and min(c[0] for c in fid) <= min(c[0] for c in out) + 2:
                out = fid
        out.sort(key=lambda c: c[0])
        return out

    def _known_rfid(self, iv):
        """The spool with this RFID tag or, from its other side, this tray_uuid: as learned here, or as 3DFP has it."""
        for k in (iv.get("tag"), iv.get("uuid")):
            if k and self.tags.get(k) in self.spools.by_code:
                return self.tags[k]
        hits = [sp["short_code"] for sp in self.spools.all() if iv.get("uuid") and self._uuid(sp) == iv["uuid"].upper()]
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def _uuid(sp):
        return str(((sp or {}).get("spool_properties") or {}).get("bambu_tray_uuid") or "").upper()

    def _resolve_rfid(self, s, iv, t, now, how_prefix=""):
        self.spools.refresh_if_stale(now, force=bool(self.prints.emptied(s)))   # its replacement may be new in 3DFP
        code, how, confirmed = None, None, True
        for x in self.slots.values():
            d = x.get("departing")
            if d and same_rfid(iv, d.get("values")):
                if not d.get("code"):
                    if x is s:  # same unidentified spool back
                        s["departing"] = None
                        s.update(state="OCCUPIED", values=iv, occupant=None, confirmed=False)
                        self.dirty = True
                        log.info("%s: same spool back (tag %s), still not identified", s["label"], iv["tag"])
                        return
                    continue
                code, confirmed = d["code"], d.get("confirmed", True)
                how = "same spool back" if x is s else "moved from %s" % x["label"]
                break
        if not code and self._known_rfid(iv):
            code, how = self._known_rfid(iv), "known RFID tag" if iv["tag"] in self.tags else "known RFID spool ID"
        cands, not_added = [], ""
        if not code:
            cands = [c for c in self._candidates(iv, True, s) if c[1]["short_code"] != self.prints.emptied(s)]
            code, how = self._set_in_3dfp(s, iv, cands, self._was_here(s)), "set in 3DFP"
            if not code:
                code, how = self._pick_rfid(cands, iv, t)
        off = self.creator.off_reason() if self.creator and not code and not cands else ""
        if off:
            not_added = "; not added to 3DFP automatically: " + off
        elif not code and not cands and self.creator and self.cfg.get("auto_create", True):
            new, how = self.creator.create(s, iv, t, self._in_use(s), now)
            if new:
                code = new
                self.tags[iv["tag"]] = new   # the new spool already carries the tag
                if iv.get("uuid"):
                    self.tags[iv["uuid"]] = new
                sp = self.spools.get(new)
                self.notify(("[dry run] " if self.dry_run else "") + "3DFP sync: " + s["label"],
                            "New spool %s added to 3DFP: %s" % (new, describe(sp)))
            else:
                not_added = "; not added to 3DFP automatically: " + how
                log.info("%s: spool not added automatically: %s", s["label"], how)
        if code:
            # a tag is only written to a spool we're sure of: not to a first-run occupant that didn't match the printer
            self._assign(s, code, iv, how_prefix + how, now, learn_tag=confirmed, confirmed=confirmed)
        else:
            self._unidentified(s, iv, now, "RFID %s %s %s #%s, %s%%%s" % (
                iv["tag"], iv["sub"] or iv["type"], iv["idx"], iv["color"], t.get("remain"), not_added), cands)

    def _was_here(self, s):
        """The spools that left this slot: 3DFP may still have them there."""
        return {(s.get("departing") or {}).get("code"), self.prints.emptied(s), s.get("occupant")}

    def _pick_rfid(self, cands, iv, t):
        if len(cands) == 1:
            return cands[0][1]["short_code"], "only matching spool"
        rem, tw = t.get("remain"), t.get("tray_weight")
        try:
            tw = float(tw)
        except (TypeError, ValueError):
            tw = 0
        if len(cands) > 1 and isinstance(rem, int) and rem >= 0 and tw > 0:
            exp = rem / 100.0 * tw
            ranked = sorted(cands, key=lambda c: abs((c[1].get("remaining_grams") or 0) - exp))
            d0 = abs((ranked[0][1].get("remaining_grams") or 0) - exp)
            d1 = abs((ranked[1][1].get("remaining_grams") or 0) - exp)
            if d0 <= 0.15 * tw and d1 - d0 >= 0.2 * tw:
                return ranked[0][1]["short_code"], "closest weight (%d g expected from %d%%)" % (exp, rem)
        return None, None

    def _resolve_hand(self, s, iv, now, source):
        self.spools.refresh_if_stale(now, force=bool(self.prints.emptied(s)))   # its replacement may be new in 3DFP
        occ = self.spools.get(s.get("occupant")) if s["state"] == "OCCUPIED" and s.get("occupant") else None
        if occ and (self._fits(iv, occ, self.cfg["hand_max_dE"]) or (
                # set in 3DFP while the printer had other settings or none: these are the first real ones, so a rough match will do
                not self._fits(s.get("values") or ident({}), occ, self.cfg["hand_max_dE"]) and iv["type"]
                and (occ.get("material") or "").upper().startswith(iv["type"]))):
            # settings corrected on the printer for the spool already there (no pull): keep it
            s.update(values=iv, confirmed=True)
            self.dirty = True
            log.info("%s: %s; still %s", s["label"], source, describe(occ))
            return
        code, how, confirmed = None, None, True
        d = s.get("departing")
        gone = self.prints.emptied(s)    # the spool that ran out here during a print: this one is another
        if d and same_settings(iv, d.get("values")) and "ran_out" not in d:
            if not d.get("code"):
                s["departing"] = None
                s.update(state="OCCUPIED", values=iv, occupant=None, confirmed=False)
                self.dirty = True
                log.info("%s: same settings as before the pull (%s); spool still not identified", s["label"], source)
                return
            code, how, confirmed = d["code"], "same spool back (%s, same settings)" % source, d.get("confirmed", True)
        if not code:
            moved = [x for x in self.slots.values() if x is not s and x.get("departing") and x["departing"].get("code")
                     and "ran_out" not in x["departing"]
                     and not x["departing"]["values"].get("tag") and same_settings(iv, x["departing"]["values"])]
            if len(moved) == 1:
                code, how = moved[0]["departing"]["code"], "moved from %s (%s)" % (moved[0]["label"], source)
        key = "%s|%s" % (iv["idx"], iv["color"])
        if not code and key in self.learned and self.learned[key] in self.spools.by_code and self.learned[key] != gone:
            code, how = self.learned[key], "your earlier answer for %s #%s" % (iv["idx"], iv["color"])
        cands = []
        if not code:
            cands = [c for c in self._candidates(iv, False, s) if c[1]["short_code"] != gone]
            code, how = self._set_in_3dfp(s, iv, cands, self._was_here(s)), "set in 3DFP (%s)" % source
            if code:
                pass
            elif len(cands) == 1 or (len(cands) > 1 and cands[0][0] < 2 and cands[1][0] >= 5):
                code, how = cands[0][1]["short_code"], "best colour match, dE %.1f (%s)" % (cands[0][0], source)
        if code:
            self._assign(s, code, iv, how, now, learn_tag=False, confirmed=confirmed)
        else:
            self._unidentified(s, iv, now, "%s %s #%s (%s)" % (iv["type"], iv["idx"], iv["color"], source), cands)

    def _await_timeout(self, s, iv, now):
        d = s.get("departing")
        self.spools.refresh_if_stale(now, force=True)   # you may have set the spool in 3DFP instead of on the printer
        code = self._set_in_3dfp(s, iv, [], self._was_here(s), never_set=True)
        if code:
            self._assign(s, code, iv, "set in 3DFP", now, learn_tag=False)
            self._from_3dfp(s, code)
            return
        if (d and same_settings(iv, d.get("values"))) or self.prints.emptied(s):
            self._resolve_hand(s, iv, now, "not set within %ds; settings unchanged" % self.cfg["confirm_seconds"])
            return
        cands = self._candidates(iv, False, s)
        self._unidentified(s, iv, now, "%s %s #%s, never set on the printer" % (iv["type"], iv["idx"], iv["color"]),
                           cands)

    # ---------------------------------------------------------------- outcomes
    def _to_holding(self, code):
        return {"short_code": code, "location": self.cfg["holding_location"]}

    def _leave(self, d):
        """Ops for a spool that has left its slot: to the holding location, or 0 g when it ran out during a print (3DFP
        then moves it to Empty). Nothing when 3DFP has it empty already."""
        if "ran_out" not in d:
            return [self._to_holding(d["code"])]
        self.prints.zeroed(d["code"])
        return [{"short_code": d["code"], "remaining_grams": 0}] if d["ran_out"] and self.spools.get(d["code"]) else []

    def _send(self, ops, why, now):
        self.writer.send(ops, why, now)

    def _displace(self, s, keep, now, why):
        """Ops that clear slot s for spool `keep`: the spool that left it, an old occupant, 3DFP's idea of it."""
        ops, gone = [], set()
        d = s.get("departing")
        if d and d.get("code") and d["code"] != keep:
            ops += self._leave(d)
            gone.add(d["code"])
            if "ran_out" not in d:
                self.review("replaced", s, "%s was replaced in %s by %s; moved to %s." % (
                    describe(self.spools.get(d["code"])), s["label"], why, self.cfg["holding_location"]), now,
                    spool=d["code"])
        s["departing"] = None
        if s["state"] == "OCCUPIED" and s.get("occupant") and s["occupant"] != keep and s["occupant"] not in gone:
            ops.append(self._to_holding(s["occupant"]))
            gone.add(s["occupant"])
            self.review("replaced", s, "%s was replaced in %s by %s; moved to %s." % (
                describe(self.spools.get(s["occupant"])), s["label"], why, self.cfg["holding_location"]), now,
                spool=s["occupant"])
        for q in self.spools.at(s["location"]):
            c = q["short_code"]
            if c != keep and c not in gone:
                ops.append(self._to_holding(c))
                gone.add(c)
                self.review("replaced", s, "3DFP showed %s in %s, but the printer now has %s there; moved to %s."
                            % (describe(q), s["label"], why, self.cfg["holding_location"]), now, spool=c)
        return ops

    def _assign(self, s, code, iv, how, now, learn_tag, confirmed=True):
        sp = self.spools.get(code)
        for x in self.slots.values():  # the spool's own departure (same spool back / move) is cancelled
            d = x.get("departing")
            if x is not s and d and d.get("code") == code:
                x["departing"] = None
            if x is not s and x["state"] == "OCCUPIED" and x.get("occupant") == code:
                x.update(occupant=None, confirmed=False)
                self.review("conflict", x, "%s is now in %s, but the sync thought it was in %s." % (
                    describe(sp), s["label"], x["label"]), now, spool=code)
        ops = self._displace(s, code, now, describe(sp))
        op = {"short_code": code, "location": s["location"]}
        if learn_tag and iv.get("tag"):
            u = iv.get("uuid")
            # its other side: 3DFP keeps the tag it has, because it stores one per spool
            other_side = u and (self.tags.get(u) == code or self._uuid(sp) == u.upper())
            if self.tags.get(iv["tag"]) != code and not other_side:
                op["bambu_tag_id"] = iv["tag"]
                if u:
                    op["bambu_spool_id"] = u
            self.tags[iv["tag"]] = code
            if u:
                self.tags[u] = code
        if not self.spools.is_at(sp, s["location"]) or len(op) > 2:
            ops.append(op)
        if s.get("occupant") != code or s["state"] != "OCCUPIED":
            s["since"] = int(now)      # for the plugin: is this newer than its spool list?
        s.update(state="OCCUPIED", occupant=code, confirmed=confirmed, values=iv, t_insert=None, t_done=None,
                 t_await=None, pending_setting=None)
        self.dirty = True
        log.info("%s: %s -> %s", s["label"], describe(sp), how)
        self._send(ops, "%s: %s, %s" % (s["label"], code, how), now)
        self.prints.assigned(s, code, now)

    def _unidentified(self, s, iv, now, what, cands):
        ops = self._displace(s, None, now, "an unidentified spool")
        s.update(state="OCCUPIED", occupant=None, confirmed=False, values=iv, t_insert=None, t_done=None,
                 t_await=None, pending_setting=None)
        self.dirty = True
        top = [c[1]["short_code"] for c in cands[:8]]
        self.review("unknown_spool", s, "Which spool is in %s? %s. %d possible: %s" % (
            s["label"], what, len(cands), ", ".join(describe(c[1]) for c in cands[:4]) + (" ..." if len(cands) > 4 else "")
            if cands else "none in 3DFP") + self.prints.waiting_text(s), now, candidates=top)
        self._send(ops, "%s: unidentified spool" % s["label"], now)


# =============================================================================== prints: a spool replaced part-way
JOBS_FILE, SWAPS_FILE = "print_jobs.json", "spool_swaps.json"   # in the Orca plugin's data folder


def fed_slots(pr):
    """The AMS slots whose filament is loaded in a nozzle now, as {(ams_id, slot)}; None when the message doesn't say.
    `snow` is ams_id * 256 + slot on every extruder; older printers only have tray_now (ams_id * 4 + slot)."""
    info = ((pr.get("device") or {}).get("extruder") or {}).get("info")
    out = set()
    if isinstance(info, list) and any("snow" in e for e in info):
        for e in info:
            v = int(e.get("snow", 65535))
            if v >> 8 < 254 and v & 255 < 254:
                out.add((v >> 8, v & 255))
        return out
    try:
        v = int((pr.get("ams") or {}).get("tray_now"))
    except (TypeError, ValueError):
        return None
    if v < 16:
        out.add((v // 4, v % 4))
    elif 128 <= v < 254:
        out.add((v, 0))
    return out


class PrintTracker:
    """When a spool runs out (or is swapped) during a print, the rest of that print is deducted from its replacement.

    The Orca plugin deducts a whole print when it's sent, from the spools loaded then, and leaves print_jobs.json: each
    spool's grams by the end of each layer. This follows the print on the printer. A slot that empties marks the layer. When
    the new spool is known (same slot, or another slot by AMS auto-refill) and the print has gone on, the new spool
    is charged with what the print still needed. A spool that ran out is set to 0 g; one that was only swapped gets back
    what it didn't use. The result goes to spool_swaps.json, which the plugin shows in its history."""
    ACTIVE = ("RUNNING", "PAUSE", "PREPARE", "SLICING")
    FED_SECONDS = 60
    RUNOUT = 0x8011      # the last four digits of the printer's "filament has run out" errors (0700-8011, 0701-8011, ...)
    RETRY = [60, 120, 300, 600, 1800]

    def __init__(self, eng, folder):
        self.eng, self.folder = eng, folder
        self.path = os.path.join(eng.data, "prints.json")
        st = load_json(self.path, {}) if folder else {}
        self.prints = st.get("prints", {})   # printer -> {"key", "state", "layer", "job", "groups", "pending"}
        self.due = st.get("due", [])         # deductions that aren't confirmed by 3DFP yet
        self.used_jobs = st.get("used_jobs", [])
        self.fed, self.dirty, self.jobs_at = {}, False, None

    def save(self):
        if self.dirty and self.folder:
            save_json(self.path, {"prints": self.prints, "due": self.due, "used_jobs": self.used_jobs[-50:]})
            self.dirty = False

    # ---------------------------------------------------------------- following a print
    def on_status(self, pv, pr, now):
        if not self.folder or not pr.get("gcode_state"):
            return
        state = str(pr["gcode_state"]).upper()
        ident_ = _nz(pr.get("subtask_id")) or "%s|%s" % (pr.get("gcode_file"), pr.get("subtask_name"))
        p = self.prints.get(pv.name)
        fed = fed_slots(pr)
        if state == "RUNNING":       # not in a pause: a spool taken out then was swapped, unless the printer says it ran out
            for slot in fed or ():
                self.fed[(pv.name,) + slot] = now
        self.raw = {"gcode_state": state, "loaded": sorted(fed or ()), "tray_now": (pr.get("ams") or {}).get("tray_now"),
                    "exist": (pr.get("ams") or {}).get("tray_exist_bits"), "print_error": pr.get("print_error"),
                    "layer": pr.get("layer_num"), "hms": pr.get("hms")}
        if state in self.ACTIVE and (p is None or p["key"] != ident_ or p["state"] not in self.ACTIVE):
            if p:
                self._ended(pv.name, p, now)
            keep = p["pending"] if p else {}     # a replacement that still has to be identified
            p = self.prints[pv.name] = {"key": ident_, "state": state, "t": now, "layer": 0, "job": None, "groups": [],
                                        "pending": {}, "old": (p or {}).get("old", []) + list(keep.values())}
            self.dirty, self.jobs_at = True, None
        if p is None:
            return
        try:
            error = int(pr.get("print_error") or 0) & 0xFFFF == self.RUNOUT
        except (TypeError, ValueError):
            error = False
        if error and not p.get("runout"):
            p["runout"] = [list(k[1:]) for k in self._fed_last(pv.name)] or [[-1, -1]]
            self.dirty = True
        elif state == "RUNNING" and not error and p.get("runout"):
            p["runout"], self.dirty = None, True
        if state in self.ACTIVE:
            try:
                layer, total = int(pr.get("layer_num") or 0), int(pr.get("total_layer_num") or 0)
            except (TypeError, ValueError):
                layer, total = 0, 0
            if state == "RUNNING":
                if p["job"] is None:
                    self._attach(pv, p, total, now)
                if layer != p["layer"]:
                    p["layer"], self.dirty = layer, True
            for x in p["pending"].values():
                self._follow(pv, p, x, state, fed, now)
        elif p["state"] in self.ACTIVE:
            self._ended(pv.name, p, now)
        if state != p["state"]:
            p["state"], self.dirty = state, True

    def _attach(self, pv, p, total, now):
        """Find the plugin's record of this print: this printer's newest one, with the same number of layers."""
        path = os.path.join(self.folder, JOBS_FILE)
        try:
            at = os.path.getmtime(path)
        except OSError:
            return
        if (at, total, pv.name) == self.jobs_at:   # looked at already, and nothing changed
            return
        self.jobs_at = (at, total, pv.name)
        jobs = [j for j in load_json(path, []) if (j.get("printer") or "").lower() == pv.name.lower()
                and j.get("id") not in self.used_jobs and not j.get("undone") and 0 <= now + 60 - j.get("t", 0) < 12 * 3600]
        job = jobs[-1] if jobs else None
        if not job or not total or job.get("layers") != total:
            return
        p["job"] = {"id": job["id"], "layers": total}
        for g in job["spools"]:
            slot = next((k for k, s in self.eng.slots.items() if k.startswith(pv.name + "|")
                         and g["code"] in (s.get("occupant"), (s.get("departing") or {}).get("code"))), None)
            if slot:
                p["groups"].append({"code": g["code"], "name": g.get("name") or "", "slot": slot, "start": 0.0,
                                    "took": float(g["took"]), "after": g.get("after"), "used": g["used"]})
        self.used_jobs.append(job["id"])
        self.dirty = True
        log.info("%s: following the print (%d layers): %s", pv.name, total,
                 ", ".join("%s %.0f g" % (g["code"], g["used"][-1]) for g in p["groups"]) or "no spool in a known slot")

    def _fed_last(self, name):
        """The slots that were printing until the last status with filament loaded."""
        times = {k: t for k, t in self.fed.items() if k[0] == name}
        last = max(times.values(), default=0)
        return [k for k, t in times.items() if t == last]

    @staticmethod
    def used_at(g, layer):
        """Grams used while printing this layer: half-way between the end of the one before and its own end."""
        u = g["used"]
        n = max(0, min(int(layer), len(u) - 1))
        return round((u[max(0, n - 1)] + u[n]) / 2, 2)

    # ---------------------------------------------------------------- a slot empties
    def pulled(self, s, now):
        """Called when a slot empties, before it's cleared. -> grams 3DFP still shows on the spool when it ran out during
        a print, else None."""
        key = next((k for k, x in self.eng.slots.items() if x is s), None)
        if not self.folder or not key:
            return None
        name = key.split("|")[0]
        p = self.prints.get(name) or {}
        x = next((q for q in [(p.get("pending") or {}).get(key)] + [o for o in p.get("old", []) if o["slot"] == key] if q), None)
        if x:
            x.pop("new", None)
            _n, _kind, ams, slot = key.split("|")
            if x["resumed"] and p.get("state") in self.ACTIVE and x in p["pending"].values() \
                    and self.fed.get((name, int(ams), int(slot)), 0) <= x.get("t_in", 0):
                x["resumed"], self.dirty = False, True      # taken out again before the print used it
            if x["resumed"]:   # the replacement left before anyone knew which spool it was
                self.eng.review("sync_problem", s, "The spool that replaced %s in %s during a print was never identified, so "
                                "%.0f g hasn't been deducted from it." % (x["g"]["code"], s["label"],
                                                                        x["g"]["used"][-1] - x["x"]), now)
                self._drop(name, x)
            return None
        if p.get("state") not in ("RUNNING", "PAUSE") or not s.get("occupant"):
            return None
        g = next((g for g in p["groups"] if g["slot"] == key and g["code"] == s["occupant"]), None)
        if not g:
            return None
        used = self.used_at(g, p["layer"])
        if g["used"][-1] - used < 0.5:
            return None            # its part of the print is done
        _n, _kind, ams, slot = key.split("|")
        fed = (now - self.fed.get((name, int(ams), int(slot)), -1e9) <= self.FED_SECONDS
               or [int(ams), int(slot)] in (p.get("runout") or []))
        left = max(0.0, g["took"] + float(g["after"] or 0) - (used - g["start"]))
        ran_out = fed and left <= self.cfg["ran_out_max_left"]
        p["pending"][key] = {"slot": key, "g": g, "layer": p["layer"], "x": used, "fed": fed, "ran_out": ran_out,
                             "loaded": [list(k[1:]) for k, t in self.fed.items() if k[0] == name and now - t <= self.FED_SECONDS],
                             "values": s.get("values"), "resumed": False, "zeroed": False, "job": p["job"], "t": now}
        self.dirty = True
        log.info("%s: %s %s during a print, at layer %s of %s: about %.0f g of %.0f g used, %.0f g to go", s["label"],
                 g["code"], "ran out" if ran_out else "was taken out", p["layer"], p["job"]["layers"], used,
                 g["used"][-1], g["used"][-1] - used)
        log.info("%s: the printer said %s", s["label"], json.dumps(getattr(self, "raw", None)))
        return float(g["after"] or 0) if ran_out else None

    @property
    def cfg(self):
        return self.eng.cfg

    def _follow(self, pv, p, x, state, fed, now):
        """While the print goes on: the tail of the old filament, AMS auto-refill, and a refilled slot."""
        if state != "RUNNING" or x["resumed"]:
            return
        ams, slot = (int(v) for v in x["slot"].split("|")[2:])
        if pv.bits["tray_exist_bits"] >> exist_bit(ams, slot) & 1:
            x["resumed"] = self.dirty = True
            x["t_in"] = now
            return
        if x["fed"] and x["ran_out"]:       # AMS auto-refill: another slot with the same filament has taken over
            for a, b in fed or ():
                key = "%s|ams|%d|%d" % (pv.name, a, b)
                s = self.eng.slots.get(key)
                if ([a, b] not in x["loaded"] and s and s["state"] == "OCCUPIED" and same_settings(s["values"], x["values"])
                        and not any(g["slot"] == key for g in p["groups"])):
                    x["resumed"] = self.dirty = True
                    log.info("%s: AMS auto-refill took over from %s", s["label"], self.eng.slots[x["slot"]]["label"])
                    x["backup"] = key
                    return
        used = self.used_at(x["g"], p["layer"])     # still printing with what's left in the tube
        if used != x["x"]:
            x.update(x=used, layer=p["layer"])
            self.dirty = True

    def _ended(self, name, p, now):
        for key, x in list(p["pending"].items()):
            if not x["resumed"]:
                del p["pending"][key]
                self.dirty = True
                log.info("%s: the print ended without a new spool; nothing more deducted", self.eng.slots[key]["label"])

    # ---------------------------------------------------------------- the new spool is known
    def _waiting(self, key):
        p = self.prints.get(key.split("|")[0]) or {}
        return [x for x in list((p.get("pending") or {}).values()) + p.get("old", []) if x["slot"] == key and not x.get("backup")]

    def _key_of(self, s):
        return next((k for k, x in self.eng.slots.items() if x is s), "")

    def emptied(self, s):
        """The spool that ran out in this slot during a print, while its replacement isn't known yet."""
        return next((x["g"]["code"] for x in self._waiting(self._key_of(s)) if x["ran_out"]), None)

    def waiting_text(self, s):
        x = next(iter(self._waiting(self._key_of(s))), None)
        return " It replaced %s during a print: %.0f g will be deducted from the spool you name." % (
            x["g"]["code"], x["g"]["used"][-1] - x["x"]) if x else ""

    def zeroed(self, code):
        for p in self.prints.values():
            for x in list(p["pending"].values()) + p.get("old", []):
                if x["g"]["code"] == code:
                    x["zeroed"] = self.dirty = True

    def assigned(self, s, code, now):
        """The engine knows which spool is in this slot now."""
        for x in self._waiting(self._key_of(s)):
            if code == x["g"]["code"]:     # the same spool went back in
                if x["zeroed"] and x["g"]["after"]:
                    self.eng._send([{"short_code": code, "remaining_grams": int(round(x["g"]["after"]))}],
                                   "%s: the same spool is back, not empty" % s["label"], now)
                self._drop(x["slot"].split("|")[0], x)
            else:
                x["new"], self.dirty = code, True

    def _drop(self, name, x):
        p = self.prints[name]
        p["pending"] = {k: v for k, v in p["pending"].items() if v is not x}
        p["old"] = [v for v in p.get("old", []) if v is not x]
        self.dirty = True

    def tick(self, now):
        if not self.folder:
            return
        for name, p in self.prints.items():
            for x in list(p["pending"].values()) + p.get("old", []):
                if x.get("backup"):
                    x["new"] = (self.eng.slots.get(x["backup"]) or {}).get("occupant")
                if x.get("new") and x["resumed"]:
                    self._split(name, p, x, now)
        for d in list(self.due):
            if now >= d.get("next", 0):
                self._deduct(d, now)
        self.save()

    def _split(self, name, p, x, now):
        """Queue the change: the rest of the print goes to the new spool, which may run out in its turn."""
        g, total = x["g"], x["g"]["used"][-1]
        rest, spent = round(total - x["x"], 2), round(x["x"] - g["start"], 2)
        self._drop(name, x)
        slot = x.get("backup") or x["slot"]
        self.due.append({"id": "swap-%s-%d" % (x["job"]["id"], int(x["t"])), "job": x["job"]["id"], "printer": name,
                         "layer": x["layer"], "layers": x["job"]["layers"], "slot": self.eng.slots[slot]["label"],
                         "old": g["code"], "old_name": g["name"], "ran_out": x["ran_out"], "left": g["after"],
                         "back": 0 if x["ran_out"] else max(0.0, round(g["took"] - spent, 1)),
                         "new": x["new"], "rest": rest, "tries": 0})
        if g in p["groups"]:
            sp = self.eng.spools.get(x["new"]) or {}
            p["groups"].remove(g)
            p["groups"].append({"code": x["new"], "name": self._name(sp), "slot": slot, "start": x["x"],
                                "took": min(rest, float(sp.get("remaining_grams") or 0)),
                                "after": max(0, (sp.get("remaining_grams") or 0) - rest), "used": g["used"]})

    @staticmethod
    def _name(sp):
        return " ".join(str(v) for v in (sp.get("material"), sp.get("material_type"), sp.get("color")) if v)

    # ---------------------------------------------------------------- 3DFP
    def _undone(self, job):
        return any(j.get("id") == job and j.get("undone") for j in load_json(os.path.join(self.folder, JOBS_FILE), []))

    def _later(self, d, now, why):
        d["next"] = now + self.RETRY[min(d["tries"], len(self.RETRY) - 1)]
        d["tries"] += 1
        self.dirty = True
        log.warning("deducting %.0f g from %s waits (%s); retry at %s", d["rest"], d["new"], why, hhmmss(d["next"]))

    def _deduct(self, d, now):
        """Weights are sent as absolute values worked out from a fresh list, and remembered before sending, so a request
        whose answer got lost is never deducted twice."""
        eng, spools = self.eng, self.eng.spools
        if self._undone(d["job"]):
            log.info("the print's deduction was undone: nothing deducted from %s", d["new"])
            self.due.remove(d)
            self.dirty = True
            return
        if not eng.dry_run:
            if getattr(eng.writer, "outbox", None):
                return self._later(d, now, "earlier updates are waiting")
            if not spools.refresh_if_stale(now, force=True, low_ok=True):
                return self._later(d, now, "the spool list couldn't be refreshed")
        sent, ops, rows = d.get("sent") or {}, [], []
        for code, change in ((d["new"], -d["rest"]), (d["old"], d["back"])):
            sp = spools.get(code)
            if not change or not sp:
                if code == d["new"]:
                    eng.review("sync_problem", None, "%s isn't in 3DFP any more: %.0f g not deducted." % (code, d["rest"]), now)
                continue
            have = float(sp.get("remaining_grams") or 0)
            before, target = sent.get(code) or (have, None)
            if target is None or (have < target if change > 0 else have > target):   # not sent yet, or it didn't arrive
                before, target = have, int(round(max(0, min(10000, have + change))))
                if target != have:
                    ops.append({"short_code": code, "remaining_grams": target})
            sent[code] = [before, target]
            rows.append((code, sp, before, target))
        d["sent"], self.dirty = sent, True
        self.save()
        if ops:
            if eng.dry_run:
                eng.writer.send(ops, "%s: spool replaced during a print" % d["slot"], now)
            else:
                try:
                    res = eng.writer._request(ops)
                except Transient as e:
                    return self._later(d, now, str(e))
                append_jsonl(eng.writer.sent_path, {"t": hhmmss(now), "why": "spool replaced during a print", "ops": ops,
                                                    "results": res})
                for op, r in zip(ops, res):
                    if r.get("error"):
                        eng.review("sync_problem", None, "3DFP refused the update for %s (%s): %s" % (
                            op["short_code"], json.dumps(op), r["error"].get("message")), now, spool=op["short_code"])
                        rows = [w for w in rows if w[0] != op["short_code"]]
                    else:
                        spools.apply(op, r)
        self.due.remove(d)
        self._record(d, rows, now)

    def _record(self, d, rows, now):
        items = [{"code": code, "name": self._name(sp), "grams": round(before - target, 1), "after": target,
                  "location": sp.get("location"), "location_code": sp.get("location_code")}
                 for code, sp, before, target in rows if before != target]
        if d["ran_out"] and d["left"]:
            sp = self.eng.spools.get(d["old"]) or {}
            items.append({"code": d["old"], "name": d["old_name"] or self._name(sp), "grams": float(d["left"]), "after": 0,
                          "location": "Shelf", "location_code": None})
        got = next((before - target for code, _sp, before, target in rows if code == d["new"]), 0)
        what = "%s %s at layer %s of %s" % (d["old"], "ran out" if d["ran_out"] else "was replaced", d["layer"], d["layers"])
        text = "%s. %.0f g deducted from %s, now in %s%s." % (
            what, got, describe(self.eng.spools.get(d["new"])), d["slot"],
            "" if got >= d["rest"] - 1 else " (the print needed %.0f g)" % d["rest"])
        log.info("%s: %s", d["printer"], text)
        self.eng.notify(("[dry run] " if self.eng.dry_run else "") + "3DFP sync: " + d["slot"], text)
        if items and not self.eng.dry_run:
            path = os.path.join(self.folder, SWAPS_FILE)
            old = load_json(path, [])
            try:
                save_json(path, (old if isinstance(old, list) else [])[-49:] + [{
                    "id": d["id"], "kind": "swap", "source": "AMS Sync", "printer": d["printer"], "note": what,
                    "when": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "items": items}])
            except OSError as e:
                log.warning("couldn't write %s for the Orca plugin: %s", SWAPS_FILE, e)


# =============================================================================== running
def setup_logging(data_dir, console=True):
    os.makedirs(data_dir, exist_ok=True)
    log.setLevel(logging.INFO)
    for h in list(log.handlers):
        h.close()
        log.removeHandler(h)
    fh = RotatingFileHandler(os.path.join(data_dir, "sync.log"), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(fh)
    if console and sys.stdout is not None:  # pythonw (the logon task) has no console
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(ch)


def load_cfg():
    conf = probe.load_conf()
    cfg = copy.deepcopy(DEFAULTS)
    cfg.update(conf.get("sync") or {})
    return conf.get("printers") or [], cfg


FIND_LOCK = threading.Lock()   # one listener for printer announcements at a time, and one printers.json writer


def find_printer(p, seconds=20):
    """The IP address the printer with this serial announces on the network now, or None if it isn't heard."""
    with FIND_LOCK:
        return (probe.discover(seconds, want=[p["serial"]]).get(p["serial"]) or {}).get("ip")


def save_printer_ip(p, ip):
    """Keep a printer's new address in printers.json (called once it has accepted a connection there)."""
    with FIND_LOCK:
        conf = probe.load_conf()
        for row in conf.get("printers") or []:
            if row.get("serial") == p["serial"]:
                row["ip"] = ip
        probe.save_conf(conf)


def connect(p):
    """Connect to a printer. When its saved address doesn't answer, look for it by serial number: routers hand out
    new addresses. A new address is saved after the printer accepted the connection."""
    try:
        return probe.Mqtt(p["ip"], "bblp", p["access_code"])
    except OSError as e:
        ip = find_printer(p)
        if not ip or ip == p["ip"]:
            raise
        name = p.get("name") or p["serial"]
        log.info("%s: no answer at %s (%s), but it announces itself at %s", name, p["ip"], e, ip)
        m = probe.Mqtt(ip, "bblp", p["access_code"])
        p["ip"] = ip
        try:
            save_printer_ip(p, ip)
            log.info("%s: new address %s saved in printers.json", name, ip)
        except OSError as e2:
            log.warning("%s: couldn't save the new address: %s", name, e2)
        return m


class Reach:
    """Raises one review item (with a notification) when a printer stays unreachable, and closes it when it's back.
    last_seen.json keeps the times, so restarting the PC doesn't start the count again."""
    GAP = 120      # no tick for this long: the PC was asleep, so give the printers time to reconnect
    SETTLE = 900   # connection problems must have lasted this long in this run

    def __init__(self, eng, cfg, data_dir, names, now):
        self.eng, self.limit = eng, float(cfg.get("offline_alert_hours") or 0) * 3600
        self.path = os.path.join(data_dir, "last_seen.json")
        self.last = load_json(self.path, {})
        self.names, self.failing, self.error = list(names), {}, {}
        self.saved = self.ticked = now
        for n in self.names:
            self.last.setdefault(n, now)
        save_json(self.path, self.last)
        self.open = {i["suggest"]: i["id"] for i in load_reviews(eng.review_path)
                     if i.get("open") and i["kind"] == "printer_offline"}   # printer name -> review id

    def seen(self, name, now):
        self.last[name] = now
        self.failing.pop(name, None)
        if name in self.open:
            self.eng.close_review(self.open.pop(name), "%s is connected again" % name, now)
        if now - self.saved >= 600:
            self.saved = now
            save_json(self.path, self.last)

    def problem(self, name, error, now):
        self.failing.setdefault(name, now)
        self.error[name] = error

    def tick(self, now):
        if now - self.ticked > self.GAP:
            self.failing = {n: now for n in self.failing}
        self.ticked = now
        for n in self.names:
            away = now - self.last[n]
            if self.limit and n in self.failing and n not in self.open and away >= self.limit \
                    and now - self.failing[n] >= self.SETTLE:
                self.eng.review("printer_offline", None, "%s hasn't been reachable for %d hours (%s), so its AMS changes "
                                "aren't reaching 3DFP. Check that it's on and on this network, and that its access code "
                                "hasn't changed." % (n, away // 3600, self.error.get(n)), now, suggest=n)
                self.open[n] = self.eng.review_seq


def printer_thread(p, q, stop, out=None):
    name, backoff = p.get("name") or p.get("serial"), 5
    while not stop.is_set():
        try:
            m = connect(p)
            m.subscribe("device/%s/report" % p["serial"])
            m.publish("device/%s/request" % p["serial"], {"pushing": {"sequence_id": "1", "command": "pushall"}})
            log.info("%s: connected", name)
            backoff = 5
            for topic, msg in m.messages(time.time() + 10 * 365 * 86400):
                if stop.is_set():
                    break
                if msg is not None:
                    q.put((name, msg))
                while out is not None and not out.empty():   # the printer reports every second, so this doesn't wait long
                    m.publish("device/%s/request" % p["serial"], {"print": dict(out.get(), sequence_id="2")})
            m.close()
        except Exception as e:
            log.warning("%s: connection problem (%s); retrying in %ds", name, e, backoff)
            q.put((name, {"_problem": str(e)}))
            stop.wait(backoff)
            backoff = min(backoff * 2, 120)


def single_instance():
    """Hold a lock on run.lock for the life of the process; a second `run` exits instead of doubling up."""
    import msvcrt
    os.makedirs(DATA, exist_ok=True)
    fh = open(os.path.join(DATA, "run.lock"), "a+")
    fh.seek(0)
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log.warning("Another sync.py run is already active; exiting.")
        sys.exit(0)
    return fh


def lock_held():
    import msvcrt
    path = os.path.join(DATA, "run.lock")
    if not os.path.exists(path):
        return False
    with open(path, "a+") as fh:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    return False


def make_writer(cfg, api, spools):
    if cfg.get("mode") == "live":
        return LiveWriter(api, DATA, spools, cfg)
    return DryRunWriter(DATA, spools)


def cmd_run(args):
    printers, cfg = load_cfg()
    setup_logging(DATA)
    _lock = single_instance()  # noqa: F841  (kept open until exit)
    if not printers:
        raise SystemExit("No printers in %s" % probe.CONF)
    api = Api()
    spools = SpoolStore(api, os.path.join(DATA, "spools_full.json"), cfg)
    try:
        spools.start(time.time())
    except Exception as e:
        log.error("can't start: the spool list couldn't be read from 3DFP (%s)", e)
        raise
    live = cfg.get("mode") == "live"
    eng = Engine(cfg, spools, make_writer(cfg, api, spools), Notifier(cfg["notify"]), DATA, dry_run=not live)
    if cfg.get("auto_create", True):
        eng.creator = SpoolCreator(api, spools, cfg, DATA, dry_run=not live)
        eng.creator.enabled = plugin_add_spools
    feed = PluginFeed(cfg, eng, time.time())
    write_plugin_marker(cfg, time.time())
    folder = os.path.dirname(match.plugin_settings_path())
    if cfg.get("split_prints", True) and os.path.isdir(folder):
        eng.prints = PrintTracker(eng, folder)
    log.info("%s %s", "LIVE: updates are sent to 3DFP." if live else "DRY RUN: nothing will be sent to 3DFP.",
             "First run: slots will be compared with 3DFP." if eng.first_run else "Continuing from saved state.")
    reach = Reach(eng, cfg, DATA, [p.get("name") or p.get("serial") for p in printers], time.time())
    q, stop = queue.Queue(), threading.Event()
    for p in printers:
        out = queue.Queue()
        if live and p.get("set_filament"):
            eng.setters[p.get("name") or p.get("serial")] = out.put
        threading.Thread(target=printer_thread, args=(p, q, stop, out), daemon=True).start()
    try:
        while True:
            try:
                name, msg = q.get(timeout=1)
                if "_problem" in msg:
                    reach.problem(name, msg["_problem"], time.time())
                else:
                    reach.seen(name, time.time())
                    eng.on_message(name, msg, time.time())
            except queue.Empty:
                pass
            spools.catch_up(time.time())
            eng.tick(time.time())
            reach.tick(time.time())
            feed.tick(time.time())
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        stop.set()
        eng.dirty = True
        eng.save()


# =============================================================================== rescan
def scan_printers(printers, timeout=30):
    """One full status message per printer (fresh connection + pushall)."""
    out = {}
    for p in printers:
        name = p.get("name") or p.get("serial")
        m = connect(p)
        try:
            m.subscribe("device/%s/report" % p["serial"])
            m.publish("device/%s/request" % p["serial"], {"pushing": {"sequence_id": "1", "command": "pushall"}})
            for topic, msg in m.messages(time.time() + timeout):
                ams = ((msg or {}).get("print") or {}).get("ams")
                if isinstance(ams, dict) and isinstance(ams.get("ams"), list) and "tray_exist_bits" in ams:
                    out[name] = msg
                    break
        finally:
            m.close()
        if name not in out:
            raise SystemExit("%s sent no full status within %ds" % (name, timeout))
    return out


def iv_text(iv, t=None):
    if not iv:
        return "empty"
    rem = (t or {}).get("remain")
    kind = "set by hand"
    if iv["tag"]:
        kind = "RFID %s%%" % rem if isinstance(rem, int) and rem >= 0 else "RFID"
    return "%s %s #%s %s" % (iv["type"], iv["sub"] or iv["idx"], iv["color"], kind)


def build_plan(eng):
    """Decide, for every slot, which 3DFP spool should be there. Rows that can't be decided get status 'choose'."""
    sp = eng.spools
    slots = eng.slots
    for s in slots.values():           # first-run occupants that don't match the printer are up for grabs
        if not s["confirmed"]:
            s["occupant"] = None
    taken = {s["occupant"] for s in slots.values() if s["confirmed"] and s.get("occupant")}

    def raw(key):
        parts = key.split("|")
        pv = eng.printers[parts[0]]
        if parts[1] == "ext":
            return pv.ext.get(int(parts[2])) or {}
        return pv.trays.get((int(parts[2]), int(parts[3]))) or {}

    rows = []
    order = sorted(slots.items(), key=lambda kv: (0 if (kv[1]["values"] or {}).get("tag") else 1, kv[1]["label"]))
    for key, s in order:
        there = [q["short_code"] for q in sp.at(s["location"])]
        present = s["state"] == "OCCUPIED"
        iv = s["values"] if present else None
        t = raw(key)
        row = {"key": key, "slot": s["label"], "location": s["location"], "printer": iv_text(iv, t),
               "there": there, "pick": None, "how": "", "status": "ok", "choices": [], "identical": False,
               "tag": (iv or {}).get("tag") or "", "uuid": (iv or {}).get("uuid") or ""}
        if not present:
            row.update(status="clear" if there else "ok", how="slot is empty")
        elif s["confirmed"]:
            row.update(pick=s["occupant"], how="matches")
            if len(there) > 1:
                row["status"] = "clear"
        else:
            rfid = bool(iv["tag"])
            cands = [c for c in eng._candidates(iv, rfid, s) if c[1]["short_code"] not in taken]
            pick, how = None, None
            if rfid and eng._known_rfid(iv) and eng._known_rfid(iv) not in taken:
                pick, how = eng._known_rfid(iv), "known RFID tag"
            elif rfid:
                pick, how = eng._pick_rfid(cands, iv, t)
            elif len(cands) == 1 or (len(cands) > 1 and cands[0][0] < 2 and cands[1][0] >= 5):
                pick, how = cands[0][1]["short_code"], "best colour match, dE %.1f" % cands[0][0]
            if pick:
                taken.add(pick)
                row.update(status="clear", pick=pick, how=how)
            else:
                codes = [c[1]["short_code"] for c in cands]
                fids = {c[1].get("filament_id") for c in cands}
                row.update(status="choose", choices=codes, how="%d possible spools" % len(cands),
                           identical=len(codes) > 1 and len(fids) == 1)
        rows.append(row)
    rows.sort(key=lambda r: r["slot"])
    for n, r in enumerate(rows, 1):
        r["n"] = n
    return rows


def plan_ops(rows, choices, any_identical, hold):
    """-> (ops, decided {key: (code|None, applied)}). Holding moves come first, so slots are free for placements."""
    used, decided, errors = set(), {}, []
    for r in rows:
        if r["status"] != "choose" and r.get("pick"):
            used.add(r["pick"])
    for r in rows:
        c = choices.get(r["n"])
        pick, applied = r.get("pick"), r["status"] in ("ok", "clear")
        if r["status"] == "choose":
            if c == "keep":
                pick, applied = (r["there"][0] if r["there"] else None), True
            elif c == "none":
                pick, applied = None, True
            elif c:
                pick, applied = c, True
            elif any_identical and r["identical"]:
                pick = next((x for x in r["choices"] if x not in used), None)
                applied = pick is not None
            else:
                pick, applied = None, False
            if pick and pick in used:
                errors.append("row %d: %s is already used for another slot" % (r["n"], pick))
            if pick:
                used.add(pick)
        elif c:
            errors.append("row %d doesn't need a choice" % r["n"])
        decided[r["key"]] = (pick, applied)
    if errors:
        raise SystemExit("\n".join(errors))
    to_hold, place = [], []
    for r in rows:
        pick, applied = decided[r["key"]]
        if not applied:
            continue
        for c in r["there"]:
            if c != pick and c not in used and c not in [o["short_code"] for o in to_hold]:
                to_hold.append({"short_code": c, "location": hold})
        if pick:
            op = {"short_code": pick, "location": r["location"]}
            if r["tag"]:
                op["bambu_tag_id"] = r["tag"]
                if r["uuid"]:
                    op["bambu_spool_id"] = r["uuid"]
            if pick not in r["there"] or len(op) > 2:
                place.append(op)
    # a placement into a slot that 3DFP still shows another moving spool in must wait until that spool has moved
    # (3DFP answers 409 location_conflict otherwise)
    where = {c: r["location"] for r in rows for c in r["there"]}
    ordered, pending = [], list(place)
    while pending:
        moved = {o["short_code"] for o in ordered}
        ready = [o for o in pending if not any(where.get(x["short_code"]) == o["location"] and
                                               x["short_code"] not in moved and x is not o for x in pending)]
        nxt = ready[0] if ready else pending[0]   # a swap cycle: let the conflict retry sort it out
        ordered.append(nxt)
        pending.remove(nxt)
    return to_hold + ordered, decided


def print_plan(rows, spools, hold):
    def d(c):
        return describe(spools.get(c))
    print("\nRESCAN PLAN: what 3DFP should say is in each AMS slot\n")
    for group, title in (("ok", "Already right (no change)"), ("clear", "Will be updated"),
                         ("choose", "Needs your choice (no change unless you choose)")):
        rs = [r for r in rows if r["status"] == group]
        if not rs:
            continue
        print("== %s: %d" % (title, len(rs)))
        for r in rs:
            now3 = ", ".join(d(c) for c in r["there"]) or "nothing"
            print("%3d  %-18s printer: %s" % (r["n"], r["slot"], r["printer"]))
            print("     %-18s 3DFP now: %s" % ("", now3))
            if group == "clear":
                moves = ["%s -> %s" % (c, hold) for c in r["there"] if c != r["pick"]]
                if r["pick"]:
                    moves.append("%s -> this slot (%s)" % (d(r["pick"]), r["how"]))
                print("     %-18s plan: %s" % ("", "; ".join(moves)))
            elif group == "choose":
                print("     %-18s %s%s:" % ("", r["how"], ", all the same filament" if r["identical"] else ""))
                for c in r["choices"][:6]:
                    print("     %-18s   %s" % ("", d(c)))
                if len(r["choices"]) > 6:
                    print("     %-18s   ... %d more" % ("", len(r["choices"]) - 6))
        print()


def cmd_rescan(args):
    printers, cfg = load_cfg()
    setup_logging(DATA)
    plan_path = os.path.join(DATA, "rescan_plan.json")
    if not args.apply:
        api = Api()
        spools = SpoolStore(api, os.path.join(DATA, "spools_full.json"), cfg)
        spools.load_full()
        scratch = os.path.join(DATA, "rescan_scratch")
        os.makedirs(scratch, exist_ok=True)
        eng = Engine(cfg, spools, DryRunWriter(scratch, spools), Notifier(False), scratch, fresh=True)
        now = time.time()
        for name, msg in scan_printers(printers).items():
            eng.on_message(name, msg, now)
        eng.tags.update(load_json(os.path.join(DATA, "state.json"), {}).get("tags", {}))
        rows = build_plan(eng)
        save_json(plan_path, {"t": now, "rows": rows, "slots": eng.slots, "tags": eng.tags})
        print_plan(rows, spools, cfg["holding_location"])
        ops, _ = plan_ops(rows, {}, False, cfg["holding_location"])
        print("Without any choices: %d spool updates in 1 request. Plan saved; apply within 30 minutes with\n"
              "  python -I sync.py rescan --apply [--choose N=CODE|keep|none ...] [--any-identical]" % len(ops))
        return
    plan = load_json(plan_path, None)
    if not plan or time.time() - plan["t"] > 1800:
        raise SystemExit("No rescan plan from the last 30 minutes: run  python -I sync.py rescan  first.")
    if lock_held():
        raise SystemExit("The sync service is running. Stop its scheduled task first.")
    choices = {}
    for c in args.choose or []:
        n, _, v = c.partition("=")
        choices[int(n)] = v.strip()
    api = Api()
    spools = SpoolStore(api, os.path.join(DATA, "spools_full.json"), cfg)
    spools.load_full()
    for n, v in choices.items():
        if v not in ("keep", "none") and not spools.get(v):
            raise SystemExit("row %d: no spool %s in 3DFP" % (n, v))
    rows = plan["rows"]
    ops, decided = plan_ops(rows, choices, args.any_identical, cfg["holding_location"])
    writer = LiveWriter(api, DATA, spools, cfg)
    moved = []  # the dry run's files are kept aside; put back if 3DFP doesn't take the update
    for f in ("state.json", "review.jsonl", "dryrun.jsonl", "reconcile.json", "inbox.jsonl"):
        src = os.path.join(DATA, f)
        if os.path.exists(src):
            dst = os.path.join(DATA, f.replace(".", "_before_rescan.", 1))
            os.replace(src, dst)
            moved.append((src, dst))
    eng = Engine(cfg, spools, writer, Notifier(cfg["notify"]), DATA, dry_run=False, fresh=True)
    eng.slots, eng.tags = plan["slots"], dict(plan.get("tags") or {})
    now = time.time()
    results = []
    if ops:
        writer.send(ops, "initial rescan", now)
        if writer.outbox:
            writer.outbox = []
            writer._save()
            problems = [i["message"] for i in load_reviews(eng.review_path)]
            for src, dst in moved:
                if os.path.exists(src):
                    os.remove(src)
                os.replace(dst, src)
            raise SystemExit("3DFP didn't take the update; nothing changed locally.\n" + "\n".join(problems))
        results = [res for b in load_json_lines(writer.sent_path) if b.get("why") == "initial rescan"
                   and b.get("t") == hhmmss(now) for res in b.get("results", [])]
    last = {}
    for res in results:            # a conflict that the retry fixed counts as accepted
        last[res["short_code"]] = res
    failed = {c for c, res in last.items() if res.get("error")}
    results = list(last.values())
    for r in rows:
        s = eng.slots[r["key"]]
        pick, applied = decided[r["key"]]
        if applied and pick not in failed:
            s.update(occupant=pick if s["state"] == "OCCUPIED" else None, confirmed=s["state"] == "OCCUPIED")
            if r["tag"] and pick:
                eng.tags[r["tag"]] = pick
        else:
            s.update(occupant=(r["there"][0] if r["there"] and s["state"] == "OCCUPIED" else None), confirmed=False)
        s["departing"] = None
    eng.dirty = True
    eng.save()
    os.remove(plan_path)
    print("Sent %d updates to 3DFP: %d accepted, %d refused%s." % (
        len(results), len(results) - len(failed), len(failed), " (see: python -I sync.py review)" if failed else ""))
    print("Quota left: %s. Slot state saved; start the service to keep 3DFP in step." % api.remaining)


def cmd_mode(args):
    conf = probe.load_conf()
    conf.setdefault("sync", {})["mode"] = args.mode
    probe.save_conf(conf)
    print("mode set to %s in %s (restart the service to apply)" % (args.mode, probe.CONF))


def replay(files, spools_file, data_dir, cfg=None, tail_seconds=None, notify=False):
    """Feed recorded captures (probe.py jsonl with timestamps) through a fresh engine. Returns (ops, reviews)."""
    cfg = cfg or copy.deepcopy(DEFAULTS)
    os.makedirs(data_dir, exist_ok=True)
    for f in ("state.json", "review.jsonl", "dryrun.jsonl", "reconcile.json"):
        try:
            os.remove(os.path.join(data_dir, f))
        except FileNotFoundError:
            pass
    spools = SpoolStore(cfg=cfg)
    spools.load_file(spools_file)
    sent = []
    eng = Engine(cfg, spools, DryRunWriter(data_dir, spools, out=sent), Notifier(notify), data_dir)
    eng.reviews_out = []
    events = []
    for path in files:
        base = os.path.basename(path)
        printer, day = base.split("_")[0], base.split("_")[1]
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                row = json.loads(line)
                if "t" not in row:
                    continue
                t = time.mktime(time.strptime(day + " " + row["t"], "%Y%m%d %H:%M:%S"))
                events.append((t, printer, row["msg"]))
    events.sort(key=lambda e: e[0])
    last = None
    for t, printer, msg in events:
        eng.on_message(printer, msg, t)
        eng.tick(t)
        last = t
    if last is not None:
        end = last + (tail_seconds if tail_seconds is not None else cfg["grace_seconds"] + cfg["confirm_seconds"] + 5)
        eng.tick(end)
    return eng, sent, eng.reviews_out


def cmd_replay(args):
    setup_logging(args.data)
    eng, sent, reviews = replay(args.files, args.spools, args.data)
    print("\n%d update batches, %d review items" % (len(sent), len(reviews)))


def load_json_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError:
        return []


def load_reviews(path):
    """review.jsonl holds items and {"close": id} lines; returns the items with "open" set accordingly."""
    items, closed = {}, {}
    for row in load_json_lines(path):
        if "close" in row:
            closed[row["close"]] = row.get("how")
        elif "id" in row:
            items[row["id"]] = row
    for i, how in closed.items():
        if i in items:
            items[i] = dict(items[i], open=False, closed=how)
    return [items[k] for k in sorted(items)]


def cmd_status(args):
    st = load_json(os.path.join(DATA, "state.json"), None)
    _, cfg = load_cfg()
    if not st:
        print("No state yet: run  python sync.py run")
        return
    spools = {s["short_code"]: s for s in (load_json(os.path.join(DATA, "spools_full.json"), {}).get("data") or [])}
    now = time.time()
    print("Mode: %s   Service running: %s\n" % (cfg.get("mode"), "yes" if lock_held() else "no"))
    print("%-20s %-9s %-4s %s" % ("slot", "state", "ok", "occupant"))
    for key in sorted(st["slots"]):
        s = st["slots"][key]
        occ = describe(spools.get(s["occupant"])) if s.get("occupant") else "-"
        extra = ""
        if s.get("departing"):
            d = s["departing"]
            extra = "  [leaving: %s, %ds left]" % (d.get("code") or "unidentified", max(0, d["deadline"] - now))
        print("%-20s %-9s %-4s %s%s" % (s["label"], s["state"], "yes" if s.get("confirmed") else "no", occ, extra))
    items = load_reviews(os.path.join(DATA, "review.jsonl"))
    outbox = load_json(os.path.join(DATA, "outbox.json"), [])
    print("\nOpen review items: %d   Updates waiting to be sent: %d   Known RFID tags: %d"
          % (sum(1 for i in items if i.get("open")), len(outbox), sum(1 for k in st.get("tags", {}) if len(k) <= 16)))


def cmd_assign(args):
    append_jsonl(os.path.join(DATA, "inbox.jsonl"), {"action": "assign", "slot": args.slot, "value": args.code})
    print("Sent to the sync service%s." % ("" if lock_held() else
                                           " (it isn't running now; it applies this when it next starts)"))


def cmd_review(args):
    if args.action in ("answer", "close"):
        if args.id is None or (args.action == "answer" and not args.value):
            raise SystemExit("usage: review answer ID CODE-or-LOCATION   |   review close ID")
        append_jsonl(os.path.join(DATA, "inbox.jsonl"), {"id": args.id, "action": args.action,
                                                         "value": " ".join(args.value or [])})
        print("Sent to the sync service%s." % ("" if lock_held() else
                                               " (it isn't running now; it applies this when it next starts)"))
        return
    items = [i for i in load_reviews(os.path.join(DATA, "review.jsonl")) if i.get("open")]
    if not items:
        print("No open review items.")
    for i in items:
        print("#%d %s %-14s %s" % (i["id"], i["t"], i["kind"], i["message"]))
        if i.get("candidates"):
            print("      candidates: %s" % ", ".join(i["candidates"]))
    if items:
        print("\nAnswer:  python -I sync.py review answer ID CODE                      (which spool is in the slot)\n"
              "         python -I sync.py review answer ID Shelf: Closet Shelf 3     (where a held spool went)\n"
              "         python -I sync.py review close ID")
    rec = load_json(os.path.join(DATA, "reconcile.json"), [])
    if rec:
        print("\nFirst-run differences between the printers and 3DFP (reconcile.json): %d slots" % len(rec))
        for r in rec:
            print("  %-20s printer: %-40s 3DFP: %s" % (r["slot"], r["printer"], r["threedfp"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    rv = sub.add_parser("review")
    rv.add_argument("action", nargs="?", choices=["list", "answer", "close"], default="list")
    rv.add_argument("id", nargs="?", type=int)
    rv.add_argument("value", nargs="*")
    rs = sub.add_parser("rescan")
    rs.add_argument("--apply", action="store_true")
    rs.add_argument("--choose", action="append", help="N=CODE, N=keep or N=none for a 'needs your choice' row")
    rs.add_argument("--any-identical", action="store_true",
                    help="for rows where every possible spool is the same filament, take any free one")
    asg = sub.add_parser("assign", help='say which spool is in a loaded slot, e.g. assign "H2C AMS A-4" shRREUSwK')
    asg.add_argument("slot")
    asg.add_argument("code")
    md = sub.add_parser("mode")
    md.add_argument("mode", choices=["live", "dry_run"])
    r = sub.add_parser("replay")
    r.add_argument("files", nargs="+")
    r.add_argument("--spools", default=os.path.join(DATA, "spools_full.json"))
    r.add_argument("--data", default=os.path.join(DATA, "replay"))
    a = ap.parse_args()
    {"run": cmd_run, "status": cmd_status, "review": cmd_review, "replay": cmd_replay, "rescan": cmd_rescan,
     "mode": cmd_mode, "assign": cmd_assign}[a.cmd](a)


if __name__ == "__main__":
    main()
