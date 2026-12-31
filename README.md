# 3DFP AMS Sync

Keeps your [3dfilamentprofiles.com](https://3dfilamentprofiles.com) (3DFP) spool locations in step with what is loaded in your
Bambu Lab printers' AMS units. When you swap a spool, the new one is moved to that slot's 3DFP location and the old one goes to a
holding shelf for you to put away. It works for RFID spools (exact) and for spools you set by hand on the printer (best colour match, or
it asks). The rules are in [DESIGN.md](DESIGN.md).

It's the companion to the [3D Filament Profiles plugin for OrcaSlicer](https://github.com/macdat-git/orcaslicer-3dfp-plugin):
with locations kept current, the plugin links each filament slot to the right spool and deducts what a print uses.

> Unofficial community tool, not affiliated with 3D Filament Profiles or Bambu Lab.

**Requirements**
- Windows (it uses Windows notifications and Task Scheduler). Python 3.10 or newer (tested with 3.12), standard library only.
- A 3DFP API key (the API subscription, or a Patreon tier that includes it).
- Bambu Lab printers on the same network, each with its **access code** (printer screen: Settings → Network / LAN).
  Developed with an H2C (AMS 2 Pro + AMS HT) and a P2S. It uses the printers' local MQTT, which works in cloud mode as well.

## Setup

1. **Get the code:** download the ZIP from GitHub (**Code → Download ZIP**) and unpack it, or
   ```powershell
   git clone https://github.com/macdat-git/3dfp-ams-sync.git
   ```
2. **API key:** if you use the OrcaSlicer 3DFP plugin, the service reads the key from the plugin's settings, so there's nothing
   else to do. Otherwise set it for your user account:
   ```powershell
   [Environment]::SetEnvironmentVariable("THREEDFP_API_KEY", "3dfp_...", "User")
   ```
3. **Printers:** find them on the network and write `%APPDATA%\3dfp-ams-sync\printers.json`:
   ```powershell
   python -I probe.py discover --write
   ```
   Open `printers.json` and fill in each printer's `access_code`. Set `name` to the printer's name **as your 3DFP locations use it**.
   For example, `"name": "H2C"` goes with locations `Printer: H2C, AMS: A-1`. Then check that every slot can be read:
   ```powershell
   python -I probe.py probe
   ```
4. **3DFP locations:** the service only moves spools between locations that exist in 3DFP (**My Locations** on the website). The API
   can't create them. You need:
   - one location per AMS slot: `Printer: H2C, AMS: A-1` … `D-4`, and `Printer: H2C, AMS: HT-A-1` for an AMS HT;
   - external holders, which are named in `printers.json` under `"sync": {"external_locations": {...}}`. The defaults are
     `Printer: P2S, External Spool` and `Printer: H2C, External Spool 1` / `2`;
   - the holding location `Shelf: To Review` (a shelf called *To Review*, with no capacity limit). To use another name, set `"holding_location"`.

   A missing location shows up as a review item that names it.
5. **Dry run first:** a new setup starts in `dry_run` mode, which logs what it would send and changes nothing.
   ```powershell
   python -I sync.py rescan          # compares every slot with 3DFP and prints a plan (sends nothing)
   python -I sync.py run             # watch the printers; Ctrl+C to stop. Swap a spool and see what it would do
   ```
   When you're happy with it, apply the rescan plan, then switch to live:
   ```powershell
   python -I sync.py rescan --apply
   python -I sync.py mode live
   ```
6. **Run it at logon:** create a task that starts the service a minute after you log on. Use `pythonw.exe` so it has no window:
   ```powershell
   $py = (Get-Command pythonw.exe).Source
   $act = New-ScheduledTaskAction -Execute $py -Argument "-I `"$PWD\sync.py`" run" -WorkingDirectory $PWD
   $trg = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; $trg.Delay = "PT1M"
   Register-ScheduledTask -TaskName "3DFP AMS Sync" -Action $act -Trigger $trg -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0)
   ```
   A lock file stops a second copy from running. After changing settings, restart the task.

## Updating

The OrcaSlicer plugin doesn't update this service. The plugin's changelog says when a new version of it is needed. In this folder:
```powershell
Stop-ScheduledTask -TaskName "3DFP AMS Sync"
git pull
Start-ScheduledTask -TaskName "3DFP AMS Sync"
```
Without git, download the ZIP from GitHub again and replace the files between stopping and starting the task. Your settings, printers and
spool data are in `%APPDATA%\3dfp-ams-sync` and stay as they are.

## Everyday use

```powershell
python -I sync.py status                         # every slot, what's in it, pending departures, waiting updates
python -I sync.py review                         # open review items
python -I sync.py review answer ID CODE          # "the spool in that slot is CODE" (its RFID tag is remembered)
python -I sync.py review answer ID Shelf: Closet Shelf 3   # where a spool from Shelf: To Review went
python -I sync.py review close ID
python -I sync.py assign "H2C AMS A-4" CODE      # say which spool is in a loaded slot (RFID tag learned too)
python -I sync.py rescan [--apply] [--choose N=CODE|keep|none ...] [--any-identical]   # --apply: stop the service first
python -I sync.py mode live|dry_run              # then restart the task
```

Instead of answering "Which spool is this?" here, you can put the spool in that AMS location in 3DFP. The service notices within about
10 minutes at first, later less often, and remembers its RFID tag. A spool with a tag has to match the filament the printer reports.
For one without a tag, your choice in 3DFP counts, also when the printer has no filament set for that slot or still has the last one's.

**Set the filament on the printer too (optional):** a spool without a tag has no colour on the printer until you set it on the screen, and
OrcaSlicer takes its slot colours from there. With `"set_filament": true` on a printer in `printers.json` (next to its `access_code`),
the service sets the material and colour of a slot itself when you put an untagged spool in it in 3DFP.
- **Required:** LAN Only Mode and [Developer Mode](https://wiki.bambulab.com/en/knowledge-sharing/enable-developer-mode), both on, on that
  printer. Otherwise it refuses. Everything else this service does works without them.
- **What you give up:** the printer is off Bambu Cloud, so Bambu Handy and cloud printing don't work for it. Any device on your network that
  has the access code can control the printer.
- **Want to keep the cloud and Handy?** Then leave both modes and this option off, and set the filament on the printer's screen.
  [Persano's Bamboo Network Plugin](https://github.com/persano/bamboo-network-plugin) (unofficial) is an option for OrcaSlicer in that case:
  according to its documentation it can print through Bambu Cloud without Developer Mode. It can't reconnect a printer in LAN Only Mode to
  the cloud or Handy.
- It uses Bambu's generic filament for the material (*Generic PETG*), never touches a slot with an RFID spool, and waits until no print is
  running. Support filament, glass fibre and multi-colour spools you still set on the screen.
- Restart the task after changing it.

Review items also show as Windows notifications. A pulled spool waits 5 minutes before it goes to the holding location, so moving
a spool to another slot or reseating it changes nothing.

**New spools:** when the AMS reads a Bambu RFID spool that matches none of your 3DFP spools, the service adds it to 3DFP. It finds
the filament in the catalog by the tray's filament code and colour, creates the spool with its tag and the AMS fill level, and places it
in the slot. A notification names the new spool. If the catalog match isn't certain, or you already have that filament with grams
left, you get the usual "Which spool is this?" review item instead, with the reason. To turn this off, untick **Add new RFID spools
to 3DFP** in the OrcaSlicer plugin's Settings (from plugin 1.1.2; it's shown while this service runs) or set
`"sync": {"auto_create": false}` in `printers.json`. The service leaves `ams_sync.json` in the plugin's data folder so the plugin
knows to show that setting, and keeps in it which AMS positions are loaded, empty or unidentified: plugin 1.3.4 and newer show an
empty position as *Empty*.

**A spool that runs out during a print:** the OrcaSlicer plugin (1.3.0 or newer) deducts a whole print when it's sent, from the spools
loaded then. When a spool runs out and you put in another, or AMS auto-refill switches to a backup, the service works out from the
layer how much the old spool still printed and deducts the rest from the new one. The empty spool is set to 0 g (3DFP then moves it
to *Empty*) instead of going to the holding location. A notification says what was deducted, and the plugin's History shows it, with
Undo.
- The new spool has to be identified first. An RFID spool is recognised by itself; for others, set the slot on the printer. If more
  than one spool fits, you get the usual "Which spool is this?" item, and the grams are deducted once you answer it, also after the
  print.
- If you take out a spool that isn't empty and put in another, the old one gets back what it didn't use.
- A spool that 3DFP expects to hold more than 150 g isn't taken for empty (`"sync": {"ran_out_max_left": 150}`).
- The split is accurate to about one layer. External spool holders aren't covered, and the service has to be running during the print.
- To turn it off: `"sync": {"split_prints": false}`.

**Printers that change address:** when a printer doesn't answer at its saved IP address, the service listens for the
announcements Bambu printers send on the local network, finds the printer by its serial number, and saves the new address in
`printers.json`. If a printer stays unreachable for 24 hours you get a review item with a notification
(`"sync": {"offline_alert_hours": 24}`, 0 turns it off); it closes by itself when the printer is back.

**Renamed locations:** the service remembers 3DFP's code for every location it has seen a spool in, and moves spools by that code,
so renaming a printer or shelf on 3DFP doesn't break it. The API can't list locations, so a slot that never held a spool is
still addressed by its name.

**API quota:** the spool list is refreshed only when a slot changes (changes only, at most every 15 minutes). A swap is one update
request, and a new spool takes 3 or 4. Below 150 requests left, the refreshes stop; below 50, updates wait in the outbox.

**No requests left:** the service keeps following the printers with the spool list it saved last (also after a restart of the PC), and its
updates wait. They go out by themselves after the reset on the 1st (00:00 UTC). Before that, it reads the list again and drops moves to the
holding location that are out of date: the spool is back in a slot, or you moved it in 3DFP.

## Data

Everything lives in `%APPDATA%\3dfp-ams-sync\`, so no access codes or state end up in the code folder:

| File | What |
|---|---|
| `printers.json` | printer IPs, serials, access codes; `"sync": {...}` holds mode, holding location, external names and other overrides (see `DEFAULTS` in `sync.py`) |
| `location_codes.json` | 3DFP's code for each location name seen so far |
| `last_seen.json` | when each printer last sent a status |
| `state.json` | slot state, learned RFID tags |
| `prints.json` | the prints being followed, spool changes waiting for an answer, deductions not sent yet |
| `sent.jsonl` | every update and new spool sent to 3DFP, with 3DFP's answer |
| `dryrun.jsonl` | what dry run mode would have sent |
| `outbox.json` | updates waiting to be retried (network, quota, missing location) |
| `review.jsonl` | review items and their closing lines |
| `inbox.jsonl` | your `review answer/close` commands for the running service |
| `sync.log` | everything, rotated at 2 MB |

Other tools: `probe.py` (read-only printer probe and LAN discovery), `match.py` (one-off match of what's loaded against 3DFP).

## Tests

```powershell
python -I tests\test_sync.py ; python -I tests\test_live.py ; python -I tests\test_prints.py     # no printer, API key or network needed
```

The fixtures are recordings from an H2C and a P2S, with serial numbers, addresses, job names and spool codes replaced by made-up values.

## License

MIT
