"""Read-only probe of Bambu Lab printers' local MQTT, for the 3DFP AMS sync idea.

Standard library only (no paho-mqtt). Nothing here changes the printer: it subscribes to the
report topic and, unless --no-pushall is given, sends the standard "pushall" status request
(the same one Bambu Studio sends) so P/H series printers send their full state, not just deltas.

  python probe.py discover [--seconds 15] [--write]   find printers on the LAN (SSDP broadcast)
  python probe.py probe [--watch 0] [--no-pushall]    connect, print every AMS / external slot

Config: %APPDATA%\\3dfp-ams-sync\\printers.json (kept out of OneDrive because it holds access codes):
  {"printers": [{"name": "H2C", "ip": "192.168.1.50", "serial": "...", "access_code": "12345678"}]}
"""
import argparse
import json
import os
import socket
import ssl
import struct
import sys
import time

CONF_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "3dfp-ams-sync")
CONF = os.path.join(CONF_DIR, "printers.json")
TRAY_KEYS = ("tray_info_idx", "tray_type", "tray_sub_brands", "tray_color", "tag_uid", "tray_uuid",
             "remain", "tray_weight", "nozzle_temp_min", "nozzle_temp_max", "cols", "ctype")


# ---------------------------------------------------------------------------- config
def load_conf():
    try:
        with open(CONF, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"printers": []}


def save_conf(conf):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = CONF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=2)
    os.replace(tmp, CONF)


# ---------------------------------------------------------------------------- discovery
def discover(seconds, want=None):
    """Bambu printers broadcast SSDP NOTIFY packets on UDP 2021 every few seconds.
    want: serials to look for; stops as soon as all of them were heard."""
    found = {}
    socks = []
    for port in (2021, 1990):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind(("", port))
        except OSError as e:
            print("  (can't listen on UDP %d: %s)" % (port, e))
            s.close()
            continue
        s.settimeout(0.5)
        socks.append(s)
    if not socks:
        return found
    probe = b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1990\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\nST: urn:bambulab-com:device:3dprinter:1\r\n\r\n"
    for addr in (("255.255.255.255", 2021), ("239.255.255.250", 1990)):
        try:
            socks[0].sendto(probe, addr)
        except OSError:
            pass
    end = time.time() + seconds
    while time.time() < end and not (want and set(want) <= set(found)):
        for s in socks:
            try:
                data, (ip, _) = s.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            h = {}
            for line in data.decode("utf-8", "replace").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    h[k.strip().lower()] = v.strip()
            usn = h.get("usn")
            if not usn or "bambu" not in data.decode("utf-8", "replace").lower():
                continue
            if usn not in found:
                found[usn] = {"name": h.get("devname.bambu.com") or usn, "ip": h.get("location") or ip,
                              "serial": usn, "model": h.get("devmodel.bambu.com", ""),
                              "connect": h.get("devconnect.bambu.com", ""), "bind": h.get("devbind.bambu.com", "")}
                p = found[usn]
                print("  found %-20s ip %-15s serial %s  model %s  mode %s" % (p["name"], p["ip"], p["serial"],
                                                                              p["model"], p["connect"]))
    for s in socks:
        s.close()
    return found


# ---------------------------------------------------------------------------- minimal MQTT 3.1.1 over TLS
def _str(s):
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _varint(n):
    out = bytearray()
    while True:
        d, n = n % 128, n // 128
        out.append(d | (0x80 if n else 0))
        if not n:
            return bytes(out)


class Mqtt:
    def __init__(self, ip, user, password, timeout=10):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False          # printers use a self-signed certificate
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((ip, 8883), timeout=timeout)
        self.s = ctx.wrap_socket(raw, server_hostname=ip)
        self.buf = b""
        self.pid = 0
        cid = "3dfp-probe-%d" % (int(time.time()) % 100000)
        body = _str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", 60) + _str(cid) + _str(user) + _str(password)
        self.s.sendall(b"\x10" + _varint(len(body)) + body)
        t, payload = self.read_packet()
        if t != 0x20:
            raise RuntimeError("expected CONNACK, got 0x%02x" % t)
        rc = payload[1]
        if rc:
            raise RuntimeError({1: "bad protocol", 2: "client id rejected", 3: "server unavailable",
                                4: "bad username or access code", 5: "not authorized"}.get(rc, "rc %d" % rc))

    def _fill(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("printer closed the connection")
            self.buf += chunk

    def read_packet(self):
        self._fill(2)
        mult, length, i = 1, 0, 1
        while True:
            self._fill(i + 1)
            d = self.buf[i]
            length += (d & 0x7F) * mult
            mult *= 128
            i += 1
            if not d & 0x80:
                break
        self._fill(i + length)
        t, payload = self.buf[0] & 0xF0, self.buf[i:i + length]
        self.buf = self.buf[i + length:]
        return t, payload

    def subscribe(self, topic):
        self.pid += 1
        body = struct.pack("!H", self.pid) + _str(topic) + b"\x00"
        self.s.sendall(b"\x82" + _varint(len(body)) + body)

    def publish(self, topic, obj):
        body = _str(topic) + json.dumps(obj).encode("utf-8")
        self.s.sendall(b"\x30" + _varint(len(body)) + body)

    def ping(self):
        self.s.sendall(b"\xc0\x00")

    def messages(self, until):
        """Yield (topic, dict) for PUBLISH packets until the deadline; report SUBACK failures."""
        last_ping = time.time()
        while time.time() < until:
            # Keep-alive is due on time sent, not on silence: the printers report every second, so a
            # "ping when idle" never fires and the broker drops us after 1.5 x keepalive (90 s).
            if time.time() - last_ping > 30:
                self.ping()
                last_ping = time.time()
            self.s.settimeout(max(0.5, min(5, until - time.time())))
            try:
                t, p = self.read_packet()
            except (socket.timeout, TimeoutError):
                continue
            if t == 0xD0:  # PINGRESP
                continue
            if t == 0x90:
                if p[-1] == 0x80:
                    raise RuntimeError("printer refused the subscription")
                yield "__suback__", None
            elif t == 0x30:
                tl = struct.unpack("!H", p[:2])[0]
                topic = p[2:2 + tl].decode("utf-8", "replace")
                try:
                    yield topic, json.loads(p[2 + tl:].decode("utf-8", "replace"))
                except ValueError:
                    yield topic, {"_unparsed": p[2 + tl:2 + tl + 200].decode("utf-8", "replace")}

    def close(self):
        try:
            self.s.sendall(b"\xe0\x00")
            self.s.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------- report parsing
def find_trays(obj, path=""):
    """Every dict that looks like a filament slot, wherever the firmware puts it."""
    out = []
    if isinstance(obj, dict):
        if "tray_info_idx" in obj or "tray_type" in obj or "tag_uid" in obj:
            out.append((path, obj))
        for k, v in obj.items():
            out.extend(find_trays(v, path + "/" + str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            label = v.get("id") if isinstance(v, dict) and "id" in v else i
            out.extend(find_trays(v, "%s[%s]" % (path, label)))
    return out


def slot_kind(t):
    uid, uuid = str(t.get("tag_uid") or ""), str(t.get("tray_uuid") or "")
    if uid.strip("0") or uuid.strip("0"):
        return "RFID"
    if t.get("tray_info_idx") or t.get("tray_type"):
        return "manual/no tag"
    return "empty"


def show_tray(path, t):
    vals = {k: t.get(k) for k in TRAY_KEYS if k in t}
    print("    %-34s %-13s %s" % (path, slot_kind(t), json.dumps(vals)))


def probe_printer(p, watch, pushall):
    name = p.get("name") or p.get("serial")
    print("\n== %s  (%s, serial %s)" % (name, p.get("ip"), p.get("serial")))
    if not (p.get("ip") and p.get("serial") and p.get("access_code")):
        print("  skipped: ip, serial and access_code are all needed in", CONF)
        return
    dump_dir = os.path.join(CONF_DIR, "probe_output")
    os.makedirs(dump_dir, exist_ok=True)
    dump = os.path.join(dump_dir, "%s_%s.jsonl" % (name.replace(" ", "_"), time.strftime("%Y%m%d_%H%M%S")))
    got_full, n, seen, bits = False, 0, {}, {}
    deadline = time.time() + 20 + watch
    connects = 0
    with open(dump, "w", encoding="utf-8") as f:
        while time.time() < deadline:
            try:
                m = Mqtt(p["ip"], "bblp", p["access_code"])
            except Exception as e:
                print("  %s CONNECT FAILED: %s" % (time.strftime("%H:%M:%S"), e))
                if not got_full:
                    return
                time.sleep(5)
                continue
            connects += 1
            print("  %s connected to local MQTT (port 8883) with the access code%s"
                  % (time.strftime("%H:%M:%S"), "" if connects == 1 else " (reconnect %d)" % (connects - 1)))
            m.subscribe("device/%s/report" % p["serial"])
            if pushall:
                m.publish("device/%s/request" % p["serial"], {"pushing": {"sequence_id": "1", "command": "pushall"}})
                if connects == 1:
                    m.publish("device/%s/request" % p["serial"], {"info": {"sequence_id": "2", "command": "get_version"}})
            try:
                for topic, msg in m.messages(deadline):
                    if topic == "__suback__":
                        if connects == 1:
                            print("  subscription to the report topic accepted")
                        continue
                    n += 1
                    f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "msg": msg}) + "\n")
                    f.flush()
                    if "info" in msg and isinstance(msg["info"], dict) and msg["info"].get("module"):
                        mods = ["%s %s" % (x.get("name"), x.get("sw_ver")) for x in msg["info"]["module"][:4]]
                        print("  firmware:", "; ".join(mods), "...")
                    ams = (msg.get("print") or {}).get("ams")
                    if isinstance(ams, dict):
                        for k in ("tray_exist_bits", "tray_now", "tray_read_done_bits", "tray_reading_bits"):
                            if k in ams and got_full and ams[k] != bits.get(k):
                                print("  %s %s %s -> %s" % (time.strftime("%H:%M:%S"), k, bits.get(k), ams[k]))
                            if k in ams:
                                bits[k] = ams[k]
                    trays = find_trays(msg)
                    if not trays:
                        continue
                    is_full = isinstance(ams, dict) and "ams" in ams
                    if not got_full and is_full:
                        got_full = True
                        print("  full status received (%d slot entries). tray_now=%s  ams_exist_bits=%s  tray_exist_bits=%s"
                              % (len(trays), ams.get("tray_now"), ams.get("ams_exist_bits"), ams.get("tray_exist_bits")))
                        for u in ams.get("ams") or []:
                            print("    AMS id %s  info %s  humidity %s  temp %s" % (u.get("id"), u.get("info"),
                                                                               u.get("humidity"), u.get("temp")))
                        for path, t in trays:
                            show_tray(path, t)
                            seen[path] = {k: t.get(k) for k in TRAY_KEYS}
                        if not watch:
                            deadline = 0
                            break
                        print("  watching for slot changes for %ds; load/unload or edit a slot now..." % watch)
                    elif got_full:
                        if is_full:  # e.g. after a reconnect: slots gone from the list are now empty
                            here = {path for path, _ in trays}
                            for path in [q for q in seen if q not in here and "/ams/" in q]:
                                print("  %s GONE (slot no longer listed): %s" % (time.strftime("%H:%M:%S"), path))
                                del seen[path]
                        for path, t in trays:
                            cur = {k: t.get(k, (seen.get(path) or {}).get(k)) for k in TRAY_KEYS}
                            if cur != seen.get(path):
                                print("  %s CHANGE:" % time.strftime("%H:%M:%S"))
                                show_tray(path, t)
                                seen[path] = cur
            except Exception as e:
                print("  %s connection lost: %s" % (time.strftime("%H:%M:%S"), e))
                time.sleep(2)
            finally:
                m.close()
    if not got_full:
        print("  no full status in %d messages%s" % (n, "" if pushall else " (try without --no-pushall)"))
        if n == 0:
            print("  -> connected but silent: the printer may need LAN mode / Developer Mode for third-party clients")
    print("  raw messages saved to", dump)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--seconds", type=int, default=15)
    d.add_argument("--write", action="store_true", help="add found printers to printers.json (access_code left blank)")
    pr = sub.add_parser("probe")
    pr.add_argument("--watch", type=int, default=0, help="after the full status, keep printing slot changes this many seconds")
    pr.add_argument("--no-pushall", action="store_true", help="only listen; send no status request")
    pr.add_argument("--only", help="probe just the printer with this name or serial")
    a = ap.parse_args()

    if a.cmd == "discover":
        print("Listening for Bambu printers for %ds..." % a.seconds)
        found = discover(a.seconds)
        if not found:
            print("  none heard. Check the PC and printers are on the same network/subnet, and that Windows "
                  "Firewall allows Python on private networks.")
        if a.write and found:
            conf = load_conf()
            have = {p.get("serial"): p for p in conf["printers"]}
            for f in found.values():
                p = have.get(f["serial"])
                if p:
                    p["ip"] = f["ip"]
                else:
                    conf["printers"].append({"name": f["name"], "ip": f["ip"], "serial": f["serial"],
                                             "model": f["model"], "access_code": ""})
            save_conf(conf)
            print("Wrote", CONF, "- add each printer's access_code (printer screen: Settings > Network / LAN).")
        return

    conf = load_conf()
    if not conf["printers"]:
        print("No printers in", CONF, "- run: python probe.py discover --write")
        sys.exit(1)
    for p in conf["printers"]:
        if a.only and a.only not in (p.get("name"), p.get("serial")):
            continue
        probe_printer(p, a.watch, not a.no_pushall)


if __name__ == "__main__":
    main()
