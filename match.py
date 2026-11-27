"""Dry run: match what the printers have loaded (from probe.py's latest output) against 3DFP spools.

Changes nothing on 3DFP or the printers.
  python match.py            fetch /my/spools once (1 API request), cache it, then match
  python match.py --cached   reuse the cached spool list (no API request)

The API key is read from the OrcaSlicer 3DFP plugin's settings.json; it is never printed.
"""
import argparse
import glob
import json
import math
import os
import urllib.request

APP = os.environ.get("APPDATA", os.path.expanduser("~"))
CONF_DIR = os.path.join(APP, "3dfp-ams-sync")
PLUGIN_DATA = os.path.join(APP, "OrcaSlicer", "orca_plugins", "plugin_data")
PLUGIN_SETTINGS = os.path.join(PLUGIN_DATA, "threedfp_profiles", "settings.json")   # a local install's folder


def plugin_settings_path():
    """The 3DFP plugin's settings.json. An Orca Cloud install keeps it in plugin_data\\_subscribed\\<user>\\<plugin id>\\,
    a local install in plugin_data\\threedfp_profiles\\. Several can exist: the newest one with a 3DFP key wins."""
    best = None
    for path in glob.glob(os.path.join(PLUGIN_DATA, "**", "settings.json"), recursive=True):
        try:
            with open(path, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(s, dict) and str(s.get("api_key") or "").startswith("3dfp_") and "slot_spools" in s:
            t = os.path.getmtime(path)
            if best is None or t > best[0]:
                best = (t, path)
    return best[1] if best else PLUGIN_SETTINGS
CACHE = os.path.join(CONF_DIR, "spools_full.json")
API = "https://3dfilamentprofiles.com/api/v1"


def tls_context():
    """Verified TLS. Some bundled Pythons (e.g. Inkscape's) ship no CA file, so add the Windows root store."""
    import ssl
    import subprocess
    ctx = ssl.create_default_context()
    if hasattr(ssl, "enum_certificates"):
        for store in ("ROOT", "CA"):
            for der, enc, trust in ssl.enum_certificates(store):
                if enc == "x509_asn":
                    try:
                        ctx.load_verify_locations(cadata=der)
                    except ssl.SSLError:
                        pass
        return ctx
    # MinGW builds (Inkscape's python) lack enum_certificates: export the Windows roots to PEM once a day.
    pem = os.path.join(CONF_DIR, "windows_roots.pem")
    import time
    if not os.path.exists(pem) or time.time() - os.path.getmtime(pem) > 86400:
        os.makedirs(CONF_DIR, exist_ok=True)
        # .NET store API, not the Cert: drive (that drive is missing when PSModulePath comes from pwsh 7)
        ps = ("foreach($n in 'Root','CA'){foreach($l in 'LocalMachine','CurrentUser'){"
              "$s=New-Object System.Security.Cryptography.X509Certificates.X509Store($n,$l);$s.Open('ReadOnly');"
              "foreach($c in $s.Certificates){[Convert]::ToBase64String($c.RawData)};$s.Close()}}")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        if not lines:
            raise SystemExit("Couldn't export the Windows root certificates: " + r.stderr.strip()[:300])
        with open(pem, "w", encoding="ascii") as f:
            for b64 in lines:
                f.write("-----BEGIN CERTIFICATE-----\n")
                f.write("\n".join(b64[i:i + 64] for i in range(0, len(b64), 64)))
                f.write("\n-----END CERTIFICATE-----\n")
    ctx.load_verify_locations(cafile=pem)
    return ctx


def fetch_spools():
    with open(plugin_settings_path(), encoding="utf-8") as f:
        key = (json.load(f).get("api_key") or "").strip()
    if not key:
        raise SystemExit("No API key in the Orca plugin settings.")
    req = urllib.request.Request(API + "/my/spools", headers={
        "Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "3dfp-ams-sync/0.1"})
    with urllib.request.urlopen(req, timeout=30, context=tls_context()) as r:
        quota = (r.headers.get("X-RateLimit-Remaining"), r.headers.get("X-RateLimit-Limit"))
        data = json.loads(r.read())
    os.makedirs(CONF_DIR, exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    print("Fetched %d spools from 3DFP (quota left %s/%s)" % (len(data.get("data") or []), *quota))
    return data.get("data") or []


# ---------------------------------------------------------------- colour
def _lab(hexstr):
    h = (hexstr or "").lstrip("#")[:6]
    if len(h) != 6:
        return None
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    x = (0.4124 * lin[0] + 0.3576 * lin[1] + 0.1805 * lin[2]) / 0.95047
    y = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    z = (0.0193 * lin[0] + 0.1192 * lin[1] + 0.9505 * lin[2]) / 1.08883
    f = [t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116 for t in (x, y, z)]
    return 116 * f[1] - 16, 500 * (f[0] - f[1]), 200 * (f[1] - f[2])


def dE(a, b):
    la, lb = _lab(a), _lab(b)
    if not la or not lb:
        return 999
    return math.dist(la, lb)


# ---------------------------------------------------------------- printer slots
def unit_label(ams_id):
    i = int(ams_id)
    if i >= 128:
        return "HT-%s" % chr(ord("A") + i - 128)
    return "AMS %s" % chr(ord("A") + i)


def latest_slots():
    out = []
    files = glob.glob(os.path.join(CONF_DIR, "probe_output", "*.jsonl"))
    latest = {}
    for f in files:
        name = os.path.basename(f).rsplit("_", 2)[0]
        if f > latest.get(name, ""):
            latest[name] = f
    for name, f in sorted(latest.items()):
        with open(f, encoding="utf-8") as fh:
            msgs = [json.loads(l) for l in fh if l.strip()]
            msgs = [m["msg"] if "msg" in m and "t" in m else m for m in msgs]  # newer probe lines are wrapped
        full = next((m["print"] for m in msgs if "ams" in (m.get("print") or {})), None)
        if not full:
            continue
        for u in (full.get("ams") or {}).get("ams") or []:
            for t in u.get("tray") or []:
                if t.get("tray_type"):
                    out.append((name, "%s slot %d" % (unit_label(u["id"]), int(t["id"]) + 1), t))
        for t in full.get("vir_slot") or []:
            if t.get("tray_type"):
                out.append((name, "External %s" % t.get("id"), t))
    return out


def has_tag(t):
    return bool(str(t.get("tag_uid") or "").strip("0"))


def candidates(t, spools):
    mat = (t.get("tray_type") or "").upper()
    sub = (t.get("tray_sub_brands") or "").upper()
    res = []
    for s in spools:
        if (s.get("remaining_grams") or 0) <= 0:
            continue
        smat = (s.get("material") or "").upper()
        if mat and smat and mat != smat and not smat.startswith(mat):
            continue
        d = dE("#" + (t.get("tray_color") or "")[:6], s.get("rgb"))
        score = d
        if s.get("bambu_filament_id") and s.get("bambu_filament_id") == t.get("tray_info_idx"):
            score -= 5
        mt = (s.get("material_type") or "").upper()
        if sub and mt and mt in sub:
            score -= 5
        res.append((score, d, s))
    res.sort(key=lambda r: r[0])
    return res


def fmt(s):
    return "%s  %s %s %s %s  %s  %sg  @ %s" % (s["short_code"], s.get("brand"), s.get("material"),
                                              s.get("material_type") or "", s.get("color"), s.get("rgb"),
                                              s.get("remaining_grams"), s.get("location") or "-")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cached", action="store_true")
    a = ap.parse_args()
    if a.cached:
        with open(CACHE, encoding="utf-8") as f:
            spools = json.load(f).get("data") or []
        print("Using cached list: %d spools" % len(spools))
    else:
        spools = fetch_spools()

    locs = {}
    for s in spools:
        if (s.get("remaining_grams") or 0) > 0:
            locs[s.get("location") or "(none)"] = locs.get(s.get("location") or "(none)", 0) + 1
    print("\n3DFP locations in use (spools with filament left):")
    for k, v in sorted(locs.items()):
        print("  %-40s %d" % (k, v))

    print("\nLoaded slots -> best 3DFP candidates (dE = colour difference; <5 close, >15 different colour)")
    for printer, slot, t in latest_slots():
        kind = "RFID " + t.get("tag_uid") if has_tag(t) else "set by hand"
        print("\n%s %s: %s %s #%s  [%s]" % (printer, slot, t.get("tray_type"), t.get("tray_sub_brands") or t.get("tray_info_idx"),
                                         (t.get("tray_color") or "")[:6], kind))
        c = candidates(t, spools)
        if not c:
            print("    no 3DFP spool of that material with filament left")
        for score, d, s in c[:3]:
            print("    dE %5.1f  %s" % (d, fmt(s)))
        close = [r for r in c if r[1] < 5]
        print("    -> %s" % ("one clear match" if len(close) == 1 else
                              "%d close matches: needs review" % len(close) if close else "no close colour match"))


if __name__ == "__main__":
    main()
