# 3DFP AMS Sync: design

Keep 3dfilamentprofiles.com (3DFP) spool locations in step with what is loaded in the H2C and P2S AMS units,
whether a spool was identified by an RFID scan or set by hand. A spool pushed out of a slot goes to a holding
location and is flagged for review, never to a guessed shelf.

Status: design, 2026-11-23. Based on live captures from both printers (see *Observed printer behaviour*) and
the 3DFP API reference. `probe.py` and `match.py` in this folder are the read-only tools those captures came from.

---

## 1. Goals and non-goals

**Goals**
- When a slot's spool changes, move the new spool into that slot's 3DFP location and the old one to **To Review**.
- Handle RFID spools (exact) and hand-set spools (best match, or ask).
- Never lose a spool: any change that can't be resolved for certain ends in To Review with a reason.
- Fit inside the 3DFP monthly quota (1000 requests, shared with the Orca plugin).

**Non-goals (v1)**
- Filament weight in general. The Orca plugin already deducts grams per print, so this service only writes weight when a spool
  is replaced during a print (§5.6).
  RFID fill levels are used only to choose between identical spools (optional later: see §9).
- Choosing a shelf for spools that come out. That's your call during review.
- Controlling the printers. The service only reads, plus the standard `pushall` status request. One exception, off by default
  (2026-12-25): with `"set_filament": true` on a printer, it sets the material and colour of a slot whose untagged spool you chose
  in 3DFP. It needs Developer Mode; in cloud mode the P2S answers "mqtt message verify failed" (84033543).

## 2. Architecture

```
 H2C  ──MQTT/TLS 8883──┐
                       ├──>  sync.py (one Python process, stdlib only)  ──HTTPS──>  3DFP API
 P2S  ──MQTT/TLS 8883──┘         │
                                 ├─ state.json     slot occupants, pending events, tag→spool map
                                 ├─ review.jsonl   items waiting for you
                                 ├─ outbox.jsonl   3DFP updates not sent yet (offline / quota)
                                 └─ sync.log
```

- **One process, one thread per printer** for MQTT, plus one worker that sends 3DFP updates. Reuses the
  probe's stdlib MQTT client (with the keep-alive fix) and the Windows-root TLS context from `match.py`.
- **Runs on this PC** from Task Scheduler at logon (`pythonw`, no window). If the PC is off, live events are
  missed. On start, the service compares the printers' current slots with its saved state and handles each
  difference as an event, so the end result is still right (see §6).
- **Files** live in `%APPDATA%\3dfp-ams-sync\` next to `printers.json`. That keeps access codes and state out of OneDrive.
  The API key is read from the Orca plugin's settings, as `match.py` does now.

## 3. Slots and locations

A slot is `(printer, ams_id, slot_id)`, as the printer reports it. Its 3DFP location name comes from the
convention already used in your account:

| Printer report | 3DFP location |
|---|---|
| `ams_id` 0/1/2/3, slot 0–3 | `Printer: H2C, AMS: A-1` … `D-4` |
| `ams_id` 128/129 (AMS HT), slot 0 | `Printer: H2C, AMS: HT-A-1`, `HT-B-1` |
| `vir_slot` 254/255 (external holder) | the name set in `printers.json` → `external_locations`, e.g. `Printer: P2S, External` (Q3) |

The mapping is computed, so no config is needed. The API has no endpoint that lists locations, and a test write would move a spool.
So on start the service compares its slot names with the locations seen in the spool list and warns about any it hasn't seen.
The first `422 invalid_location` stops writes for that slot and raises a review item that names the missing location.

**Holding location:** `To Review` (Q2). You create it once in My Locations with no capacity limit.

## 4. What the service knows about each slot

```
slot state:  EMPTY ──insert──> READING ──RFID read done──> OCCUPIED (confirmed)
                │                  └──no tag──> AWAITING_ID ──you confirm on screen──> OCCUPIED (confirmed)
                │                                    └──10 min, no confirmation──> OCCUPIED (unconfirmed)
             OCCUPIED ──pulled──> DEPARTING (5 min grace) ──> EMPTY
```

For each slot it saves: occupant short code (or none), confirmed or not, last printer values (filament code,
colour, tag, spool ID), and when it last changed.

## 5. Event rules

Times come from the captures. The H2C sends full status every 1–2 s, so nothing depends on timing being exact.

### 5.1 Spool pulled (slot disappears from the report, its bit in `tray_exist_bits` clears)
1. Slot → DEPARTING; the occupant is kept for a **5-minute grace period**.
2. If that same spool shows up in another slot within the grace period (matched by tag or by your confirmation),
   it's a **move**: one update, old slot → new slot. Nothing goes to review.
3. If the same slot gets a spool back and it turns out to be the same one (same tag, or the printer restores the same
   untagged values and you don't set anything different), there's **no change**.
4. Otherwise, when the grace period ends: occupant → `To Review`, reason "unloaded from H2C AMS A-4" (Q1).

### 5.2 RFID spool inserted
The read finishes about 20 s after insertion (`tray_reading_bits`, then `tray_read_done_bits`, and the slot reappears with a
non-zero `tag_uid` and `tray_uuid`). The fill level `remain` arrives about 20 s after that, so wait up to 60 s for it.

1. **Known tag or spool ID** (in the local tag map, or `bambu_tray_uuid` in 3DFP): that's the spool. A Bambu spool has a tag on
   each side with its own `tag_uid`; `tray_uuid` is the same on both, so it decides. The other side's tag is only remembered
   locally, because 3DFP stores one tag per spool.
2. **Unknown tag:** if 3DFP has exactly one spool in this slot, not the one that just left it, and it's among the
   candidates below, that's the spool (you set it there). Otherwise look for candidates among spools with filament left:
   - the same material, and colour within ΔE < 3 of the printer's colour
   - a matching `bambu_filament_id` scores better
   - a spool that 3DFP already shows in another printer slot is excluded (it's in use), and so is one that 3DFP has with
     another spool ID

   Then decide:
   - one candidate → that's the spool
   - several → choose the one whose `remaining_grams` is closest to `remain% × tray_weight`, but only if it's
     clearly closest: within 15% of `tray_weight` (150 g for a 1 kg spool) of the expected weight, and the next
     closest is at least 20% of `tray_weight` (200 g) further away
   - **no candidate at all** (added 2026-11-26, `"auto_create": true` by default) → the spool is new to 3DFP, so the
     service adds it. It searches the catalog for a Bambu Lab filament with the tray's `tray_info_idx` and colour,
     first by the exact colour code, then by the product line (`tray_sub_brands`, e.g. `PLA Silk+`). It requires
     ΔE ≤ 3, prefers the one whose type is in the product line, and on a tie prefers the one that isn't discontinued.
     Black PETG Basic is listed as both 30101 (discontinued) and 30105, so a new spool gets 30105. It then
     creates the spool (`POST /my/spools`) with the tag, the spool ID, and `remain% × tray_weight` grams, or the
     filament's nominal weight when the fill level is unknown. The engine then moves the spool into the slot as usual, so the
     displacement and conflict rules are unchanged. Cost: 1 or 2 catalog searches + 1 create + 1 move. It is skipped,
     with a review item saying why, for a multi-colour spool, a filament not found in the catalog or matched
     ambiguously, a filament you already have with grams left (a duplicate is more likely than a new spool), an AMS
     reading of 0%, or quota below `quota_low`. Hand-set spools are never created.
   - otherwise → review item "Which spool is this? (tag 3DB7703F…, red PLA Basic, ~210 g)" with the candidates listed.
     The slot location stays empty in 3DFP until you answer, or until you put a matching spool there in 3DFP yourself. To see
     that, the spool list is refreshed 10 and 30 minutes, 1, 2, 4, 8 and 24 hours after the previous check (`recheck_minutes`), one
     request each for all open slots together, and at any other refresh. The question is then closed.
   A spool without a tag that you put in the slot in 3DFP yourself always counts, when it's the only one there and wasn't the last
   one in that slot (2026-12-25): the printer then often has no filament set, or still has the previous spool's, so there's nothing
   to compare. When you later set the filament on the printer, a rough match is enough to keep it.
3. Once identified, the service writes `bambu_tag_id` and `bambu_spool_id` to the spool in 3DFP and adds the tag to the local map.
   After that, the tag is matched exactly. (The 3DFP spool list doesn't return tag IDs, so the local map is
   the working copy and 3DFP keeps the long-term record.)

### 5.3 Untagged spool inserted
After the failed read, the printer **restores the slot's previous settings**. A different untagged spool would
look the same as the old one going back in, so the service doesn't act on the restored values.

1. Slot → AWAITING_ID for up to **10 minutes**.
2. When you set the slot on the screen or in Studio, the printer sends
   `command: "ams_filament_setting"` (ams_id, slot_id, filament code, colour). It sends this even when the values don't change. That's your confirmation.
   - If the values equal the previous occupant's and that spool was in the grace period: the same spool is back, so there's no change.
   - Otherwise, match on material and colour, ΔE < 10. (Your colours are approximate, for example the C-1 Ocean Blue is ΔE 9.5.)
     Earlier review answers are checked first: if you've told the service that `GFSNL08 + #F72323` is
     spool X, it uses X. If one spool matches, that's it. Otherwise → review item with the candidates.
   - A spool that you set in this slot in 3DFP goes before those answers, if it matches the printer's settings.
3. No confirmation after 10 minutes: the spool list is refreshed, and a matching spool that you set in this slot in 3DFP is used.
4. No confirmation after 10 minutes, and the values equal the previous occupant's: assume the same spool, OCCUPIED (unconfirmed),
   no 3DFP change. Log it so it can be checked.

Bambu filament codes for third-party presets (e.g. `GFSNL08`) don't match 3DFP's generic codes for those
spools (`GFG99`), so for untagged spools the code is only a weak hint. Material and colour carry the match.

### 5.4 Slot edited without a swap
An `ams_filament_setting` for an occupied slot that hasn't been pulled is a correction. Run the matcher again. If it picks
a different spool, the old occupant → `To Review` ("replaced by edit"), and the new one goes into the slot.

### 5.5 Writing to 3DFP
Every change is **one batch request** (`PATCH /my/spools`, up to 50 updates, applied in order), and the
order matters:
1. the outgoing spool → `To Review` (frees the slot)
2. the incoming spool → slot location (plus its tag ID / spool ID if newly learned)

Errors:
- **`409 location_conflict`** on a printer slot: 3DFP shows some other spool there and names it in
  `error.details.occupant_short_code`. Add "that spool → To Review" first, and retry once. Without that field, look the
  spool up first (`updated_since` poll). Two spools swapping slots: one waits in `To Review` until its slot is free. A
  conflict on a shelf (full, or two with the same name) becomes a review item; the spools on it aren't moved.
- Locations are sent as `location_code` when the code is known. If 3DFP doesn't know the code any more, the name is sent.
- **`422 invalid_location`:** configuration error. Stop, log it, and raise a review item.
- **Network down or `429`:** keep the update in `outbox.jsonl` and retry with backoff. Updates are never dropped.

### 5.6 A spool replaced during a print
The plugin deducts the whole print when it's sent and leaves a record in its data folder (`print_jobs.json`): per spool the grams
taken, what 3DFP had left, and the grams used by the end of each layer.

1. **Match the print:** when a print is running, take the newest record for that printer (under 12 hours old) if its layer count equals the
   printer's `total_layer_num`. Otherwise the print isn't followed.
2. **A slot of that print empties:** note the layer. The old spool's share is half-way between the totals at the end of the layer
   before and of this one; it keeps growing while the printer goes on with the filament left in the tube.
3. **Ran out or taken out?** It ran out if its filament was being printed within the last minute, or the printer reports "filament has run
   out" (error ending in 8011), and 3DFP expects at most 150 g on it. Then it's set to 0 g and skips To Review. Otherwise
   it goes to To Review as in 5.1 and gets back the grams it didn't use.
4. **The new spool:** whatever goes into the slot, identified as in 5.2 and 5.3, except that an untagged spool with the same
   settings isn't taken for the old one after a runout. Or the backup slot that AMS auto-refill switched to.
5. **Deduct** the rest of the print from it once the print has gone on and the spool is known, even if that is after the print. If the print
   ends without going on, nothing changes. A new spool that runs out in its turn is handled the same way.
6. **Never twice:** weights are sent as absolute values worked out from a fresh list, and the target is saved before sending. After a lost
   answer, the retry sees the target already there.
7. The change goes to `spool_swaps.json` in the plugin's data folder, for its History and Undo.

No real runout has been recorded yet: 2 and 3 are assumptions, tested with simulated messages only. `sync.log` gets
the raw fields (`the printer said ...`) each time, to check them against.

## 6. Start-up and the first run

**Every start:** fetch the full spool list (1 request), connect to both printers, and read the full status. For each
slot whose printer values differ from the saved state, run the same rules as a live event: an RFID spool can be resolved,
and an untagged change becomes a review item, because no confirmation will come for it.

**First run ever:** there's no saved state, and on 2026-11-23, **13 of 19 slots disagreed with 3DFP**. Sometimes the
printer was wrong, too (A-2 is set to PLA on the printer but is PETG in 3DFP). So the first run moves nothing. It builds a
**reconcile list** with one row per slot:

```
H2C A-1  printer: PLA Basic Red RFID 21%   3DFP: Bambu PETG Yellow 8xNofxbRT
         suggest: wj6ozYvgV (Bambu PLA Basic Red, 250 g) -> slot, 8xNofxbRT -> To Review
```

You accept, change or skip each row (`sync.py reconcile`). Only accepted rows are sent, as one batch.
The accepted state becomes the saved state, and live syncing starts from there.

## 7. Review

The API can't edit spool notes, so the **holding location is the flag**, and the details are kept locally:

- `review.jsonl`: one item per thing to look at: time, printer and slot, what happened, the spool (if known),
  candidates, and the suggested action.
- A **Windows notification** for each new item ("H2C A-4: couldn't tell which red PETG this is").
- `sync.py review` lists open items and lets you answer:
  - choose the spool
  - send it to a shelf (sets that location)
  - leave it in To Review
  - dismiss
  Answers for untagged spools are remembered (§5.3).

When you move a spool out of To Review on the 3DFP website, the next spool-list refresh shows it and the item is closed.

## 8. Quota budget

The Orca plugin also uses the 1000-request monthly quota (30 used so far this month). This service:

| Request | When | Monthly estimate |
|---|---|---|
| Full spool list | each start (about once a day) | about 30 |
| Changes since the last fetch (`updated_since`) | before matching, at most once per 15 min, **only when an event happened** | about 150 |
| Batch PATCH | one per resolved change | about 150 (5 swaps a day) |

That's about 330 a month. No timed polling: an hourly poll alone would cost 720.

**Guard:** every response reports the remaining quota. Below 150, the service stops refreshing the spool list and only sends updates.
Below 50, it queues everything in the outbox and raises a review item. The count is forgotten when a new month starts, so waiting updates go out then.

## 9. Later (not v1)
- Set `remaining_grams` from the RFID fill level when a spool is first identified (only if 3DFP shows the full nominal weight).
- A small local web page for review instead of the command line.
- Run on an always-on machine (a Pi or NAS) so no events are missed when the PC is off.

## 10. Build plan

A spool's departure doesn't expire while its slot is still identifying a newly inserted spool, which can take up to the
10-minute confirmation wait. This matters because the newly inserted spool may be the same one (found by the replay tests).

1. **Dry run (built 2026-11-23, `sync.py`):** the full service, but it **logs the 3DFP updates it would send** and sends none. Run it for a few days
   of normal use, then check the log against what you actually did.
2. **Reconcile:** `sync.py reconcile` for the first-run list (§6), with your approval per row.
3. **Live:** sending turned on, plus the outbox, the review list and notifications.
4. **Install:** Task Scheduler at logon, log rotation, and a status command (`sync.py status`: connections, pending items, quota).

Tests use the recorded captures in `probe_output/`. Replaying them must produce the expected events
(swap, move, unload, untagged confirmation), with no printer or API needed.

## 11. Decisions (2026-11-23)

| # | Question | Decision |
|---|---|---|
| Q1 | A spool pulled with **no replacement** | Goes to To Review after the 5-minute grace period |
| Q2 | Holding location name | `To Review` (you create it in My Locations, no capacity limit) |
| Q3 | External spool holders | **Tracked in v1.** You create one location per holder. Proposed names: `Printer: P2S, External`, `Printer: H2C, External L` and `Printer: H2C, External R`; whatever names you use go in `printers.json` (`external_locations`). Which H2C holder reports as `vir_slot` 254 and which as 255 is found with a quick load test before going live. |
| Q4 | Where it runs | This PC, started at logon; start-up catches up on changes made while it was off |
| Q5 | Python | Inkscape's bundled Python for now (works with the certificate workaround); nothing to install |

---

## Appendix: observed printer behaviour (2026-11-23)

- **Access:** local MQTT (`bblp` + access code, TLS 8883) works with both printers in **cloud mode**, and `pushall` is
  answered. No LAN-only or Developer Mode is needed for reading.
- **Units:** H2C AMS ids 0, 1, 2, AMS HT 128, 129, and external `vir_slot` 254, 255. P2S AMS 0, AMS HT 128, external 255.
- **Unload:** within a second, the slot disappears from `ams[].tray[]` and its bit in `tray_exist_bits` clears.
- **RFID insert** (H2C A-3, 14:31:44): reading starts at +2 s, `tray_now` changes during the read, read done at +19 s
  (tag and spool ID present, `remain` -1), and `remain` is filled in at +42 s.
- **Untagged insert** (H2C A-4, 14:36:38): reading starts at +4 s, read done at +24 s, and the slot comes back with the
  **previous settings** (`GFSNL08`, `#F72323`).
- **Set on screen** (14:37:52): `{"print":{"command":"ams_filament_setting","ams_id":0,"slot_id":3,"tray_id":3,
  "tray_info_idx":"GFSNL08","tray_type":"PETG","tray_color":"f72323ff","result":"success",...}}`, sent even with unchanged values.
- **RFID swap result** (H2C A-1): tag `4602B6EA…` white 28% → tag `3DB7703F…` red 21%. Four Bambu PLA Basic Red spools
  in 3DFP; the 250 g one fits 21% of 1000 g best.
- **Keep-alive:** the client must ping on a timer, regardless of incoming traffic, or the printer drops it after 90 s.
