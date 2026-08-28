# building-controls

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)

On-premises building controls for a small commercial building, running the
building it was written for.

**HVAC** is the core: **Honeywell TC500A** thermostats over **BACnet/IP**, polled
into a cache, with the building's intended schedule held in a database and a
reconciler pushing that intent onto the devices and detecting drift.

**Doors and hallway lighting** come from an **Interlogix TruPortal** panel over
SOAP. A tenant can unlock an entrance from their phone, gated behind a passkey —
Face ID or a fingerprint — because a session cookie proves somebody signed in
weeks ago and a door deserves better than that.

The web interface is server-rendered with small islands of vanilla JavaScript: no
build step, no `node_modules`, nothing to bundle. It includes a phone-sized page
a tenant uses to start the air conditioning before they arrive, open a door, and
turn the corridor lights on.

Built and verified against real hardware — **16 TC500A-N** thermostats on
firmware `01.01.16.00`, and a TruPortal panel — not against a simulator. Along
the way it documents several places where the vendor's own integration guide is
**wrong**, see
[Corrections to the vendor documentation](#corrections-to-the-vendor-documentation),
and several where the hardware behaves in ways no document mentions.

> [!WARNING]
> **This controls HVAC equipment in an occupied building.** It is not
> life-safety rated and must not be relied on for freeze protection, smoke
> control, or anything an authority having jurisdiction inspects. Keep the
> thermostats' own limits and safeties configured and working. See
> [Project status](#project-status) before deploying it anywhere that matters.

## Project status

**Running a real building, and still early.** It manages 16 thermostats across
two floors of an occupied commercial building, with tenants using it from their
phones, doors that open, and nightly verified backups. Every feature has been
exercised against real hardware rather than unit-tested in isolation.

That is not the same as mature. It has not run unattended for months, the fleet
is mid-commissioning, and the interfaces should be considered unstable — the HTTP
API and the database schema may change without a migration path until there is a
tagged release. Several findings here were made by breaking something in
production and fixing it the same day; the commit history says which.

---

## Why the database is the source of truth

Three facts, each established by testing against the hardware rather than read
from the manual:

- **The writable points have no BACnet priority array.** Setpoints,
  `ni_OccManCom` and the bypass points are plain Value objects; writes are
  last-writer-wins and a write priority is accepted and silently ignored. There
  is no protocol-level arbitration between this system and anything else on the
  network.
- **The thermostats do not support COV.** Nothing is pushed; every value is the
  result of the last poll. `read-property-multiple` is supported, which is what
  makes polling cheap (~19 ms for 16 points, versus ~197 ms read individually).
  The poll has since grown to carry all 35 points in that one request.
- **A write can be applied without being acknowledged.** A failed write response
  does *not* mean the write failed. The only way to know is to read back. This is
  a direct consequence of the transport: BACnet/IP is **UDP**, so a write can
  arrive and be executed while its acknowledgement is lost on the way back.

### BACnet does retry — but not the way TCP does

Worth being precise about, because "UDP" is often read as "fire and forget".
Confirmed services (`ReadProperty`, `ReadPropertyMultiple`, `WriteProperty`) are
acknowledged, and the device object carries `apduTimeout` (3000 ms) and
`numberOfApduRetries` (3), so a request is transmitted up to **four times over
about twelve seconds** before the stack gives up. Unconfirmed services (`Who-Is`,
`I-Am`, `TimeSynchronization`) have no acknowledgement and no retry at all.

But it is per-transaction retry, not a connection. There is no sequencing, no
congestion control, no adaptive backoff, and nothing that survives once the
retries are spent — where TCP will keep a session alive across minutes of near
total loss, BACnet gives up after four tries and the transaction fails. There is
also no exactly-once guarantee: a retransmitted write may be executed twice,
which is harmless only because writing the same value again is idempotent.

**Then note what `request_timeout_seconds` does to that.** It is an outer timeout
wrapped around the whole retry cycle, so setting it below the cycle length
silently discards retries — the request is abandoned part-way and the later
attempts never happen. Measured against an address that never answers:

| `apdu_timeout_ms` × attempts | `request_timeout_seconds` | gives up after | ends with |
|---|---|---|---|
| 3000 × 4 = 12 s | 5 (was the default) | 5.00 s | our own `TimeoutError`, mid-second-attempt |
| 3000 × 4 = 12 s | 15 | 12.01 s | BACnet's `no-response`, all four spent |
| 1500 × 4 = 6 s | 7 (**current default**) | 6.01 s | BACnet's `no-response`, all four spent |

The original pairing got one attempt and part of a second, on every request, with
no symptom other than reads failing that would have succeeded. Raising the outer
timeout alone is the wrong correction — a dead device would then hold the
sequential poll loop for twelve seconds — so each *attempt* was shortened
instead. These thermostats answer in ~640 ms, so 1500 ms is still generous, and
four attempts fit inside seven seconds.

The gateway logs a warning at startup if `request_timeout_seconds` is below
`apdu_timeout_ms × (apdu_retries + 1)`, because nothing else about that mistake
is visible from the outside.

So the database holds what the building *should* do, the thermostats hold what
they *are* doing, and a reconciler closes the gap on a loop.

## Polling, and how many devices at once

Since nothing is pushed, every value in this system is the age of its last poll,
and the shape of the poll loop is worth stating plainly: one BACnet socket, one
`ReadPropertyMultiple` per device covering all 35 points, once per interval.

```yaml
poll_interval_seconds: 30
poll_concurrency: 1       # 1 is strictly sequential; this building runs 3
```

It was sequential *by design* at first, on the reasoning that a single UDP socket
serialises everything anyway. That was circular. BACnet matches each response to
its request on (invokeID, source address) and bacpypes3 demultiplexes exactly
that way, so requests to different devices may be outstanding at once — what
actually serialised them was a lock in our own client, cited as the reason
concurrency would not help.

The reason to raise it is that a slow device otherwise delays every device behind
it, and **since retries were enabled a single request can take six seconds**.
Sequentially those add up; concurrently a cycle costs roughly the slowest device
rather than the sum. The reason to be careful is that Wi-Fi is shared and half
duplex, so a burst of simultaneous requests is the wrong shape of traffic for a
congested access point.

The default is **1**, so enabling retries did not silently change how the loop
behaves. Raising it is a measurement, not a preference: **watch `avg_poll_ms` in
the Link quality table on `/ui/system` before and after**, per device, because
the failure mode is a cycle quietly overrunning its interval — which looks
exactly like one keeping up until you compare the two numbers. The client also
serialises per device regardless of the setting, so a reconciler write never
overlaps a poll read of the same thermostat.

`tools/test_concurrency.py` models the cycle against the setting without needing
hardware.

### Polling is not what is congesting your 2.4 GHz band

Worth writing down, because it is the intuitive first suspect and the arithmetic
says otherwise. Sixteen devices, 35 points each, one request and one response per
device per interval:

| PHY rate the client negotiates | airtime per 30 s cycle | share of the band |
|---|---|---|
| 1 Mb/s (worst case, a weak distant client) | 284 ms | **0.95 %** |
| 6 Mb/s | 61 ms | 0.20 % |
| 24 Mb/s | 27 ms | 0.09 % |

Against that, **one SSID's beacons on one radio cost about 2 % continuously** at a
1 Mb/s minimum basic rate — ten times this application's entire polling load,
whether or not anything is connected. Halving the poll interval buys back a tenth
of one percent.

So if neighbouring devices are struggling, look at the radio side first:

- **How many SSIDs are broadcast on 2.4 GHz, on how many APs.** Every one costs
  beacon airtime on every radio, permanently, and 2.4 GHz has only three
  non-overlapping channels — so with four or more APs, at least two are sharing
  one and their beacons add up on it:

  | SSIDs on the channel | 2 APs sharing it, @1 Mb/s | @12 Mb/s | @24 Mb/s |
  |---|---|---|---|
  | 5 | **20 %** | 1.7 % | 0.8 % |
  | 4 | 16 % | 1.3 % | 0.7 % |
  | 2 | 8 % | 0.7 % | 0.3 % |

  Read the first column before adding an SSID. At this building, adding one for
  the BACnet network took a channel from 16 % to 20 % consumed before any device
  sent a byte — and that is the row to compare against this application's 0.2 %.
- **The rate management frames go out at.** This is the bigger lever of the two:
  the table above drops from 20 % to 1.7 % between its first and second columns.
  On Ruckus Unleashed these are *Mgmt Tx Rate* and *BSS Min Rate* per WLAN, and
  they are not equally safe. Raising **Mgmt Tx Rate** changes how beacons are
  sent and shrinks the range they carry; raising **BSS Min Rate** sets a floor
  for data and will *disconnect* clients that cannot sustain it. On a fleet with
  known-marginal units, raise the first, measure `avg_poll_ms` for a day, and
  only then consider the second.
- **Channel plan and transmit power.** Only three non-overlapping channels exist
  at 2.4 GHz. More APs on overlapping channels, or every AP at full power, makes
  congestion worse rather than better.

This application is already well behaved in the way that matters most: every
request is **unicast** to a configured address. Broadcast and multicast are sent
at the lowest basic rate to every client on the cell, and are what usually ruins
a shared 2.4 GHz band — `Who-Is` discovery lives in `tools/discover.py` and is a
commissioning aid, never part of the running system.

## Vendor documentation

Honeywell publishes both manuals. They are proprietary and not redistributed
here, so these link to Honeywell's own copies:

- [TC500A User Guide (31-00400M-11)](https://prod-edam.honeywell.com/content/dam/honeywell-edam/hbt/en-us/documents/manuals-and-guides/user-manuals/hon-ba-bms-TC500A-User-Guide-31-00400M-11.pdf?download=false)
- [TC500A BACnet Integration Guide (31-00478-06)](https://prod-edam.honeywell.com/content/dam/honeywell-edam/hbt/en-us/documents/manuals-and-guides/user-manuals/hon-ba-bms-TC500A-BACnet-Integration-Guide-31-00478-06.pdf?download=false)

Read the next section before trusting either of them on schedules and holidays.

## The access panel does not apply its own conditions to us

`ExecuteSystemActionMap` **bypasses the action map's trigger conditions** —
established by testing against the panel, twice. A condition such as *"only when
the lighting schedule is not in effect"* is evaluated when the physical input
fires the trigger, and skipped entirely when the SOAP call invokes it. A map with
no trigger group at all still executes on demand.

That is convenient until it is not, because these actions are **pulses**: the
relay is driven on for a duration and then driven **off**. Fired at eleven in the
morning while the schedule already has a floor lit, the pulse itself is harmless
and its *trailing edge* is not — ten minutes later the corridor goes dark in the
middle of the working day, and pressing the button again just restarts the same
countdown.

So the condition the panel would have applied is applied here instead, read from
the panel's own configuration rather than assumed. The action map states which
schedule guards it — trigger 7 carries `QryScheduleInWindow / QryIsNot /
EntityID 2` — and `GetSchedules` gives that schedule's days and hours. There is
no "in effect right now" operation, but the definition compared against the clock
computes the same answer.

**Relay state cannot say who lit a corridor.** `outputStatus` is a strict binary,
so a relay held on by the schedule looks identical to one held on by our own
pulse. Treating the two alike means a second press after hours is swallowed as
"already on" while the first pulse quietly runs out — the corridor goes dark on
someone who is standing in it, which is worse than the bug being fixed. So after
hours the relay is never consulted.

**Inside the window, one reading does mean something.** A relay reading *off*
while its schedule is in effect is a state nobody asked for, whatever produced
it, and there the reading is acted on rather than assumed away. Skipping on the
schedule alone assumes a lit relay it never checked — which on 2026-08-28 left a
dark third floor answering the button with "already on" for a whole afternoon.

`POST /lighting/{id}` therefore resolves to one of four outcomes:

| when | what happens | reported |
| --- | --- | --- |
| schedule in effect, relay agrees | nothing | `already_on` |
| schedule in effect, relay reads off | the schedule's own map is executed | `steady` |
| pulse would outlive the schedule's start | the schedule's own map is executed | `steady` |
| otherwise | the ordinary pulse | — |

`steady` rather than `hold`, because `hold` already means something else on these
same buttons: a lighting action of thirty minutes or more is hold-to-press.

The two `steady` rows want the same remedy for opposite reasons — one is the
schedule about to arrive, the other is the schedule already let down — and both
are recorded with which it was, because "steady" alone would not say.

The third row is a boundary the panel gets wrong for its own wall button too. A
schedule drives its relay with a **one-shot** `CmdOutputOn` on the rising edge and
never re-asserts it. A pulse started at 07:25 therefore ends at 07:35, five
minutes after the 07:30 schedule took over, and its trailing edge darkens the
corridor until the next morning. Executing the schedule's own map instead gives a
steady on with no trailing edge, and the schedule's falling edge still switches it
off at the end of the day — so even a wrong guess is bounded by one day rather
than latching a relay on indefinitely.

Details that are decisions rather than mechanics:

- Being already on is a **success**, not an error. The lights are on, which is
  what the person wanted.
- If the panel cannot be asked, it **fires anyway**. Someone standing in an unlit
  stairwell is a worse outcome than lights that switch themselves off later. The
  same reasoning covers every case the guard cannot evaluate: an unknown schedule,
  a missing drive map, or a schedule deferring to a **holiday group**, which is
  not evaluated here and would be wrong on exactly the days someone is most
  likely to be in the building alone. No schedule on this panel uses one; the
  code detects it rather than silently assuming otherwise.
- Executing a map over SOAP runs its rising-edge commands: confirmed against the
  panel on 2026-08-28, when `ExecuteSystemActionMap(3)` took a corridor's relay
  from 0 to 1 and held it there. These maps also carry a falling-edge
  `CmdOutputOff`, so a steady drive still reads the relay back afterwards and
  falls through to the ordinary pulse if it is somehow off — the assumption is
  now evidence, but a corridor should not go dark if it ever stops being true.
- **A door unlock lights a tenant's floor, and goes through the same guard.** It
  did not at first, and that is how the bug outlived its own fix: on 2026-08-28
  a tenant badged in at 13:46 onto a floor the schedule had lit at 07:30, the
  pulse rode along unguarded, and its trailing edge at 13:56 darkened the
  corridor until the next morning. An unlock is the one press nobody chooses to
  make — it arrives with the door — so it is the last one that should be able to
  do that.

## Corrections to the vendor documentation

**The BACnet Integration Guide is wrong about calendars and holidays**, and still
wrong in revision **31-00478-06**, the current published version as of August
2026. Each of these was verified by writing to a TC500A-N on firmware
`01.01.16.00` and reading the result back:

| The guide says | The hardware does |
|---|---|
| Ch. 10: *"Current implementation of thermostat does not support calendar object ... HMI is the option to configure holiday schedule"* | All 10 calendar objects work. `dateList` reads **and** writes, round-tripping exactly. Holidays are fully configurable over BACnet |
| Ch. 10: *"Thermostat does not support floating date type special events"* | `weekNDay` entries are accepted and honoured — "4th Thursday of November" works |
| Table 45: the schedule object is named `EnumSchedule` | It is named `OccSchedule`. The same document's proprietary-properties list also says `OccSchedule`, so it contradicts itself |
| `ni_BypassValue` is described as the "Bypass Value to enable Bypass Time" | It does **not** set the duration. `Cfg_Thermostat_BypOverrideTime` does. Write only `ni_BypassValue` and every bypass runs for whatever the config point holds, silently ignoring the request |
| `ni_OccManCom` is listed as the network occupancy override, with no preconditions | Inert until `Cfg_Thermostat_Override` is enabled. Without it the write succeeds, the point reads back the new value, and effective occupancy never moves |
| Ch. "List of all BACnet objects" includes 31 `Gui_*` points, among them `Gui_WiFiStatus`, `Gui_LEDStatus` and `Gui_ApplicationRevision` | **None of them exist.** The device advertises 770 objects and not one is `Gui_*`. There is no Wi-Fi signal strength, LED state or GUI diagnostic available over BACnet, whatever the point list says |

Two of those are the nastiest kind of bug: the write is accepted, the value
reads back correctly, and nothing happens. `no_BypassRemTime` is similar — it
reports the configured bypass period and was not observed decrementing, so this
project states it as a period rather than a live countdown.

Declaring the current day a holiday flips the device within ~3 seconds:
`schedule_state 0→1`, `effective_occupancy 1→2`, effective setpoints `68/76 →
55/85`.

The practical consequence is large. Because floating rules are evaluated *by the
device*, holidays are entered once as rules and never need refreshing — no annual
re-entry, no three-year horizon problem, and no need to touch 25 touchscreens.
Anyone following the guide would have built the far worse workaround.

`tools/write_test.py` reproduces all of this: it records each value, writes,
reads back, reverts, and verifies the revert.

### The occupant's own setpoint adjustment

The thermostat's home screen has a slider that temporarily moves the setpoint,
separate from the operational setpoints a manager sets. Three points describe it,
all confirmed present on firmware `01.01.16.00`:

| Point | Object | What it is |
|---|---|---|
| `no_SetpointSts` | `multi-state-output,7` | `Occ` / `UnOcc` / **`Temporary`** / `StandBy`, the device's own labels. `Temporary` means the slider has been moved and stands until the next scheduled change or the override expires |
| `no_EffSp` | `analog-output,5` | the resulting effective setpoint |
| `Cfg_Thermostat_TempOffSpLimit` | `analog-value,102` | **how far the slider may move it** — units are delta-degrees F |

Two things follow that are worth knowing before designing around this.

**The adjustment is an offset, and it is writable.** The slider does not set a
setpoint; it writes a delta:

| Point | Object | |
|---|---|---|
| `Cfg_Thermostat_HtAdjStPt` | `analog-value,257` | offset to the heating setpoint |
| `Cfg_Thermostat_ClAdjStPt` | `analog-value,256` | offset to the cooling setpoint |
| `Cfg_Thermostat_AdjStPt` | `analog-value,3` | the single-setpoint form of the two |

All are delta-degrees F, all read `0.0` when the unit is following its schedule,
and all are **plain Analog Values with no priority array** — so writing one is an
ordinary write and reverting means putting the old number back. That makes them a
far safer basis for a tenant-facing temporary adjustment than `no_EffSp`, which
is an `analog-output`: commanding that one occupies a priority slot until
something writes Null to relinquish it, and a gateway that forgets leaves the
setpoint pinned and no longer tracking the thermostat.

Note also that no `ni_*` object is a setpoint — `ni_BypassValue` in particular has
units `no-units` (95), so it is neither a temperature nor, as documented above, a
duration. The occupant path is these `Cfg_` offsets, not a network input.

**The clamp is usually wide open, but check rather than assume.** Probing all 16
units at this building found fifteen at `Cfg_Thermostat_TempOffSpLimit = 30`
delta-degrees F — wide enough to let somebody at the wall ask for 38 or 106 — and
**one at 3**. So it is not reliably a factory default across a fleet: a unit may
arrive configured, or have been narrowed by whoever installed it. Read it per
device before reasoning about what an occupant can do.

It is writable, so narrowing it is the actual control over unreasonable local
adjustment — and the only one, since the adjustment never crosses the network.
Polled and settable here as `occupant_adjust_limit`.

**A change is recorded, not just displayed.** The cache is in memory and
point-in-time, so a nudge that is cleared before anyone looks would leave no
trace. The poller writes an audit row when `setpoint_status` moves into or out of
`Temporary`, and when the offset changes while it stays there, carrying the
offsets and the effective setpoint with it. Transitions only — thirty-five values
every thirty seconds is a time-series problem wanting its own table, whereas the
question actually asked is who has been adjusting the heating.

A suite whose setpoint has been nudged shows a `temporary sp` chip on the
dashboard, because otherwise it silently departs from its schedule with nothing
to see.

### Sampled history — the `reading` table

The audit log records the moments somebody changed something. That is the wrong
shape for a question like *"is this suite warm because the neighbour turned the
cooling down?"*, whose answer lives in the temperature **between** the events.

On 2026-08-05 Suite 321 held a `+3` °F cooling offset for nine hours. The only
readings of neighbouring 326 in that whole window were its two scheduled
rollovers — and two points cannot show a relationship. Hence a second table with
a different shape:

| | audit | reading |
|---|---|---|
| written when | something changes | every `history_interval_seconds` |
| answers | who did what, when | what the building was doing |
| retention | kept | `history_retention_days`, pruned daily |

```yaml
history_interval_seconds: 300   # 0 disables recording entirely
history_retention_days: 90
```

Sampling is deliberately much slower than polling. Polling every 30 s exists so a
dead unit is noticed quickly; a room does not change temperature meaningfully in
half a minute, and a suite takes tens of minutes to respond to a setpoint change.
Five-minute samples describe the thermal behaviour just as well at a twelfth of
the rows — roughly 4,600 a day for 16 devices.

Three properties are load-bearing, and `tools/test_history.py` pins all three:

* **A device that failed its poll is absent from the sample**, not carried
  forward. Its last good values are still in the cache and rewriting them under a
  fresh timestamp would invent a reading that never happened.
* **A point missing from a poll records as `NULL`, never `0.0`.** A zero offset
  and an unread offset mean opposite things.
* **Every device in a sample shares one timestamp**, taken once per cycle, so
  comparing two suites is an equality rather than a search over a moving target.

`/health` reports what the history actually holds, on the same reasoning as
`poll_concurrency`: a recorder that silently stopped looks exactly like one that
was never switched on, and the difference only surfaces when somebody needs the
data and it is not there.

To ask the question this was built for:

```
.venv/bin/python tools/correlate.py 321 326 --days 3
```

It reads the data two ways — a lagged correlation of A's setpoint against B's
temperature, and an event study of what B did in the hours after each time A was
adjusted. It also correlates the two *temperatures* as a control, because two
suites on the same floor share weather and occupancy hours whatever the ductwork
does; a setpoint correlation no stronger than the ambient one is not evidence of
shared plant.

**Know what a suite's sensor actually measures before reading its history.** A
TC500A can average several remote sensors, and the resulting number is not "the
temperature of a room". At this building Suite 221 averages sensors across
adjacent rooms including a conference room holding fridges and a freezer, and
sits on the south-east face with the building's heaviest sun exposure. It reads
several degrees above every other suite as a matter of course. That is a property
of the sensing, not a fault, and not something the fleet average should be
compared against.

---

## Requirements

- Python 3.12+ (developed on 3.14)
- A host on the **same subnet** as the thermostats — BACnet discovery is
  broadcast-based. If it must sit elsewhere, set `foreign_bbmd`.
- TC500A thermostats with **BACnet/IP enabled** (which is Wi-Fi only on the
  TC500A-N; it cannot do BACnet/IP and MS/TP at the same time).

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config/devices.example.yaml config/devices.yaml
```

Edit `config/devices.yaml`: set `bacnet.address` to **this host's** interface
with its prefix, and list your thermostats.

```yaml
bacnet:
  address: 192.168.1.10/24    # pin the interface explicitly
devices:
  - device_id: 301            # must match the thermostat's BACnet Device ID
    address: 192.168.1.101
    name: Room 301
    zone: suite-301           # tenants are granted access by zone -- see Zones
```

> One zone per thermostat, as above, unless you mean otherwise. A zone named for
> a floor grants a tenant every suite on it, which is easy to do by accident and
> invisible once done. [Zones](#zones) has the reasoning.

> Always pin `bacnet.address`. On a host with more than one interface — an office
> LAN plus a second adapter on the thermostat subnet is the usual arrangement —
> bacpypes3 otherwise binds whichever it picks, and broadcasts leave by the wrong
> one.

## Commissioning a thermostat

**Order matters.** A new unit upgrades its own firmware the first time it reaches
the internet, so give it internet *before* it goes onto the isolated control
network:

1. Join a normal internet Wi-Fi (**Local Router** mode) and let it self-upgrade.
   Check the version under **System Status → Device information**.
2. Switch to **BACnet IP** mode, set a unique Device ID and a static address.
3. Move it onto the control VLAN.

Once on an isolated VLAN it has no route to Honeywell's cloud and will not
receive further OTA updates. That is a deliberate trade — see *Networking* below.

## Configuring a thermostat

On the touchscreen: **Config → Connection → Wi-Fi** → enable → **BACnet IP** →
**BACnet Network Settings** → set a **unique Device ID**, Network Number and UDP
port (47808) → DHCP or static. Requires the installer passcode.

- Out of the box every thermostat reports device id `4194302`. Twenty-five units
  all reporting that will collide; the gateway warns at startup if the id does
  not match your config.
- Note the MAC from **System Status → Network Status** and make a DHCP
  reservation.
- Selecting BACnet IP disables the Honeywell Occupant app.
- Switching between IP and MS/TP reboots the device.
- **AP client isolation may stay on.** It blocks broadcast discovery, but the
  gateway is config-driven and every poll and write is unicast, so only
  `tools/discover.py` is affected — run it during commissioning, or use
  `--target <ip>` to unicast at a known address.

## First run

```bash
# Create the first account (blank password prompt generates a strong one)
.venv/bin/python -m bms.useradmin add-admin herm --no-change-required

.venv/bin/python -m bms --config config/devices.yaml
```

Then open <http://127.0.0.1:8237/>.

`--no-change-required` is right here and almost nowhere else: you are creating
your *own* account, so nobody else learns the password. Every other account is
created by someone who is not its owner — see below.

## Commissioning a building, not a thermostat

Twenty-five thermostats and their tenants are too many to hand-type without
transposing a digit, and a transposed digit is a device that silently never
answers. Both loaders validate the whole file before writing anything.

```bash
# Devices -> the `devices:` block for config/devices.yaml
.venv/bin/python tools/devices_from_csv.py thermostats.csv
```

Columns `device_id, address, name, zone, mac`. Rejects duplicate ids, duplicate
addresses, malformed IPs, and `4194302` — the unconfigured default, which two
units would report simultaneously. It prints rather than editing
`config/devices.yaml`, because that file is mostly comments recording traps that
cost real time to find and every YAML library here drops them on a round trip.

```bash
# Accounts -> the database
.venv/bin/python -m bms.useradmin import-csv tenants.csv --dry-run
.venv/bin/python -m bms.useradmin import-csv tenants.csv --passwords pw.csv
```

Columns `username, display_name, role, zones, password`; only `username` is
required. Blank password means one is generated. Re-running skips accounts that
already exist. `--passwords` writes a file created mode 600, not chmod'ed
afterwards, so there is no window in which it is readable.

Given `--config`, it warns when a tenant's zone matches no device — the failure
that otherwise presents as a working login onto an empty page. See
`tools/thermostats.example.csv` and `tools/tenants.example.csv`.

## Backups

```bash
deploy/backup.sh                    # -> /usr/local/var/backups/building-controls
```

Database, config, plist, and the git SHA that was running; 30 kept; restore
instructions written into every backup directory, and each one holds a single
standalone database file. To run it nightly, see *Install the launchd jobs* in
[deploy/DEPLOY.md](deploy/DEPLOY.md) — the plists carry `CHANGEME` placeholders
that are substituted at install time, and a job installed unedited fails before
it can write a log explaining why.

This protects against a bad edit, a botched upgrade, a corrupted database, and
"what did the schedule look like last week". It does **not** protect against the
disk failing, since the copies live on that disk — point Time Machine or an
`rsync` at the destination for that, bearing in mind it carries password hashes
and the access panel's credentials. The destination sits outside the repo so a
bad checkout cannot take the backups with it.

**The gateway does not need to be stopped**, because it uses `sqlite3 .backup`
rather than copying the file. That distinction is not cosmetic: measured against
a live gateway-style connection, a plain `cp` of `bms.db` produced a file in
which `app_user` did not exist as a table, because 292 KB of committed data was
still in `bms.db-wal` awaiting a checkpoint. Each run then verifies its own
output with `PRAGMA integrity_check` and a non-zero account count, so a run that
reports success has been checked rather than assumed.

---

## The web interface

Server-rendered pages with small islands of vanilla JavaScript — no build step,
no `node_modules`, nothing to bundle or deploy. For a handful of screens over 25
devices that would be more machinery than the problem needs, on a host expected
to run unattended.

| Page | Who | What |
|---|---|---|
| `/` | everyone | Dashboard: every visible device, temperatures, what the equipment is doing, outdoor conditions |
| `/ui/devices/{id}` | everyone | Setpoints, override, bypass, live weekly schedule, zone |
| `/ui/zones` | manager | Device-to-zone mapping and tenant access |
| `/ui/schedules` | manager | Schedule groups and device assignment |
| `/ui/holidays` | manager | Holiday rules, dated one-offs, work-through |
| `/ui/system` | manager | Reconcile status, clock drift, audit log |
| `/ui/users` | admin | Accounts and zone grants |
| `/ui/security` | everyone | Passkey registration and management |
| `/ui/password` | everyone | Change your own password |
| `/t/{id}` | everyone | The mobile tenant page (below) |
| `/docs` | everyone | Interactive API explorer |

Pages read from the poll cache in process, but every *mutation* goes back through
the JSON API from the browser. Authorisation therefore lives in exactly one place
and the interface cannot grant something the API refuses; the role filtering in
the navigation only avoids dead ends.

The dashboard shows what each unit is actually doing, driven by **active stage
counts** rather than by the selected mode — a unit sitting in HEAT with nothing
energised is idle, and showing a flame for it would make every row look busy:

❄ cooling · 🔥 heating (and `aux` for backup heat) · 🍃 economizer · 💨 fan, which
spins while running and respects `prefers-reduced-motion`.

## Roles

| | tenant | manager | admin |
|---|:--:|:--:|:--:|
| View own zone, start bypass | ✅ | ✅ | ✅ |
| Setpoints, occupancy override | | ✅ | ✅ |
| Schedules, groups, holidays, exceptions | | ✅ | ✅ |
| Reconcile, audit log | | ✅ | ✅ |
| Create and remove users | | | ✅ |

### How a tenant is associated with their thermostat

There is **no direct tenant-to-device link.** The association runs through a zone
*name*, in two halves:

| | set where |
|---|---|
| a device's zone | `config/devices.yaml` (`zone:`), overridable per device on **Zones** |
| a user's zones | at account creation, or on **Users** / **Zones** |

A tenant sees a device when `device.zone` is one of their zones. So **the zone is
the unit of access**, and its granularity is entirely a naming decision:

- Name zones by floor — `floor-3` — and a tenant granted `floor-3` can see and
  control *every suite on that floor*. This is the mistake worth avoiding.
- Give each thermostat its own zone — `suite-326` — and a tenant granted
  `suite-326` gets exactly their own.

Lighting triggers are matched the same way, and those genuinely are per floor, so
a tenant usually wants **both**: `["suite-326", "floor-3"]` — their suite for the
thermostat, their floor for the hallway lights. Users can hold any number of
zones, and the creation form takes several.

A device outside a tenant's zones returns 404, not 403 — they should not learn
which other devices exist.

```bash
.venv/bin/python -m bms.useradmin add-tenant suite301 --zones suite-301 floor-3
.venv/bin/python -m bms.useradmin add-manager bldgmgr
.venv/bin/python -m bms.useradmin list
```

Passwords use scrypt. Sessions are server-side and revocable; changing a password
invalidates them. Login is throttled per username *and* client address.

### A door needs a deliberate press

Unlock is gated on a passkey assertion — Face ID or a fingerprint — and that
assertion is good for 90 seconds so that opening a garage gate, parking and
walking to the entrance does not ask twice. Those 90 seconds are also the only
interval in which a phone in a pocket could open something: outside the window a
stray tap gets a 401 and raises a biometric prompt no pocket can pass.

So the door buttons are **hold to open**, not tap. Press for 700 ms without
drifting — a fill sweeps across the button — and it *arms*; the door opens when
you **let go**. Releasing early, or dragging off the button, opens nothing.

The two-stage shape is not decoration. Firing from the hold's own timer looked
right and did not work: WebKit raises the Face ID sheet only while the page holds
user activation, and a timer callback does not, so the unlock failed with *"the
document is not focused"*. Acting on `pointerup` keeps it inside the gesture. The
safety property is unchanged and slightly stronger — the press must survive
700 ms *and* be released deliberately.

Several details here were only discoverable on a real phone. iOS begins its own
press-and-hold gesture at around 500 ms and fires `pointercancel`, which killed
every hold before it finished, until `-webkit-touch-callout:none`. `position:
relative` is not a stacking context, so the progress fill painted *behind* the
button until `isolation:isolate`. And 12 px of drift tolerance rejected honest
presses, because a thumb wanders further than that in 700 ms — it is 24 px now,
ignoring the first 120 ms while the press lands.

Lighting splits by cost. A ten-minute corridor trigger stays a plain tap, because
firing one by accident is free and it switches itself off — or, in the few
minutes before its schedule opens, stays lit until that evening, which is barely
more than the schedule was about to do anyway. Anything from thirty
minutes upward — the six-hour maintenance action that lights the building until
evening — holds like a door. That threshold is read from the panel's own
configured duration rather than from the button's name, and an action whose
duration could not be read counts as long.

### Nobody else gets to know your password

Accounts are created by someone other than their owner, which means the creator
necessarily sees the first password. There is deliberately **no field to type one
into**: the server generates it, returns it once, and the account can do nothing
until its owner replaces it.

1. An admin creates the account. A 10-character one-time password appears once on
   the Users page, to be handed over however is convenient. It is lower case with
   no `I`, `l`, `1`, `O`, `o` or `0`, because it gets read aloud and typed on a
   phone — 50 bits, which against a throttle allowing ~2,300 guesses a day is
   more margin than anything used once needs.
2. That password signs in and goes straight to *Choose your password*. Every
   other page redirects there, and every API call returns 403 with
   `password_change_required` — a forced change that can be navigated around is
   not a forced change.
3. Setting a new one clears the flag and revokes every session for the account,
   including any the admin might have opened. The browser doing the changing gets
   a fresh session so it is not signed out mid-task.

The change form asks for the current password and the new one **twice**. The
match is checked in the browser, because the server is sent a single value and
cannot compare two — a confirmation field is only meaningful where both are
visible.

Administrative resets work the same way. `PUT /users/{u}/password` takes **no
body** — it generates a fresh one-time password, returns it once, and marks the
account must-change, exactly as creation does. Setting the flag alone would not
have been enough: an admin who *chooses* the password still knows it, and a
human-chosen one may be weak or reused besides.

`--no-change-required` on `useradmin add-*` and `useradmin passwd` opts out, and
is correct only when the account is your own — `passwd` is the lockout recovery
path, where being told to change the password you just deliberately set is
absurd.

`tools/test_passwords.py` covers the lifecycle end to end — that the password is
generated rather than accepted from the caller, that it unlocks nothing but the
change form, and that it stops working once replaced.

## The tenant page — `/t/{device_id}`

The one screen a tenant needs, designed for a phone held one-handed:

- Fixed duration buttons (1–4 hours), 56 px minimum touch targets. Nobody types
  "180" in a car park.
- Status in words — "Running now — about 2h" — read back from the device, not
  from what we last asked for. Stated as a period rather than a countdown
  because `no_BypassRemTime` reports the configured duration and was not
  observed decrementing.
- Self-contained: no framework, no external assets, loads instantly on cellular.
- A failed write never claims failure, because it may still have been applied.

This is safe to expose to tenants without an approval workflow because the
**bypass timer expires on the device by itself**. The worst a stray tap costs is
a few hours of conditioning in a room they already have access to. The
non-expiring occupancy override is manager-only for exactly that reason.

## Schedules

Three layers, most specific winning:

```
schedule group   the tenant's normal week ("Standard weekday", "Six-day", …)
day override     that tenant's deviation on one weekday
exception        a dated one-off, applied by the device over both
```

Day-granularity overrides mean a group-wide change still reaches every day a
tenant has not specifically customised.

Holidays and dated exceptions **share one BACnet property**, so the reconciler
composes them together — priority 1 for one-offs, 2 for holidays, matching the
documented precedence of event over holiday over standard schedule.

```bash
curl -X POST localhost:8237/groups/seed-defaults        # 4 starting templates
curl -X POST localhost:8237/holidays/seed-us-federal    # 10 US federal holidays
curl -X POST localhost:8237/reconcile                   # push to devices now
```

The reconciler also runs every 5 minutes and is idempotent — it reports
`already_correct` and writes nothing when devices match intent.

## Zones

A zone groups thermostats for tenant access and for zone-scoped holidays.

**Config seeds a zone; the database owns it.** The split follows what changes and
who changes it — a device's BACnet id, address and MAC are facts about hardware,
but a zone changes when a tenant takes a different suite, and that is an
operational act a manager should perform at 4pm on a Friday rather than a YAML
edit and a restart. `/ui/zones` shows the mapping and moves devices between
zones; the change takes effect immediately for both access and scheduling.

A device has **exactly one zone by construction**: the override table is keyed on
device id so it can hold at most one, and a device without an override falls back
to the zone it was commissioned into.

Tenant grants are checkboxes of zones that exist, and the API validates
independently — a typo like `floor3` for `floor-3` is refused rather than
silently granting access to nothing.

## Holidays

Stored as **rules**, not dates, and scoped three ways:

| Scope | Example |
|---|---|
| `global` | The building closes on Christmas Day |
| `zone` | One tenant's company observes Good Friday |
| `device` | A single suite, for one-off cases |

Floating rules (`weekNDay`) are evaluated *by the thermostat*, so "4th Thursday
of November" is entered once and never refreshed.

When a tenant says they are working through a holiday, the **"Working…"** action
on that holiday creates a dated, zone-scoped exception which the device applies
*over* the holiday, leaving it intact for everyone else. Verified on hardware:
with a global holiday in force the device sat Unoccupied at 55/85, and the zone
exception moved it to Occupied at 68/76.

## Outdoor air

Only one thermostat needs a physical outdoor sensor. **The thermostats cannot
share it between themselves** — no COV, and they never originate reads, so there
is no mechanism by which one could push to another. `ni_OutdoorTemp` is a
writable input backed by a 600 second watchdog (`Cfg_NetOATFailDetDly`), and a
device fed by peers would not need one.

So the gateway reads the sensor and writes it to the rest:

```
Room 301 (sensor) ──read──> gateway ──write ni_OutdoorTemp──> every other room
```

All traffic stays server-to-device, so **wireless client isolation can remain
enabled** and no thermostat-to-thermostat access is required.

```yaml
outdoor_sensor_device_id: 301     # null until a sensor is fitted
outdoor_weather:                  # fallback, and cover before one is installed
  enabled: true
  zip_code: "90210"
```

**Where the sensor goes matters more than which thermostat it lands on.** Site it
on the north face, in shade, away from any surface that stores heat. Our first
one went on the roof under a stairway awning: the awning kept direct sun off it,
but the roof deck itself soaked up the day and the reading kept climbing into the
late afternoon, peaking about 13F above the regional forecast. That number is not
a display curiosity -- it is the air temperature every zone in the building makes
its economizer decision from. The same sensor on the north wall now tracks the
regional value within a degree. Compare against the forecast before you trust a
new position; a sensor that reads consistently high is worse than no sensor,
because the weather fallback would have been closer.

**Reading a thermostat back is not the same as reading its sensor.** `oa_temp`
reports whatever was last written to `ni_OutdoorTemp`, and the gateway writes to
every device except the source. Probe a candidate suite before pointing
`outdoor_sensor_device_id` at it and you get your own shared number back, which
looks like perfect agreement -- an unplugged sensor would look the same. Make the
suite the source first, restart so the config is re-read, and let one cycle pass;
only then is the value on the wire the one on the wall.

Selecting BACnet/IP disables the thermostat's own internet path and an isolated
VLAN removes it entirely, so the zip-code outdoor temperature it would otherwise
display is gone — but the gateway is dual-homed and has internet, so it supplies
the same value through the same input. Open-Meteo needs no API key.

Precedence is **sensor first, weather second**: a physical sensor is the actual
air at this building and is what economizer decisions are made from, while a
failed sensor should cost accuracy rather than the whole signal. Every weather
failure is non-fatal — a service outage must never stall a reconcile.

> `65535` is the device's "no value" sentinel, not a temperature. Sharing it
> would set a 65,535°F outdoor temperature on every other unit, so an invalid
> reading is dropped rather than propagated.

## Clock sync

The thermostats have no time source on an isolated VLAN, and the vendor guide
says daylight saving cannot be written over BACnet. So the gateway is the clock:
every reconcile cycle it reads each device's clock, and pushes this host's
**local wall-clock time** whenever drift exceeds `max_clock_drift_seconds`.

Sending local rather than UTC time is deliberate — the device has no timezone
awareness (it reports `utcOffset 0` regardless), so DST transitions are computed
here and the device never needs to know about them.

```
changed: ['clock: drift +1499s -> -0s']
```

Because `TimeSynchronization` is an unconfirmed service with no acknowledgement,
the reconciler re-reads the clock afterwards and raises an error if the sync did
not take. Current drift per device is in `GET /reconcile`.

> If a thermostat has its own DST setting enabled at the touchscreen it may also
> self-adjust. The sync corrects any disagreement within one cycle, but expect a
> few minutes of wrong time at a transition unless you disable DST on the device.

---

## Repository layout

```
bms/
  bacnet.py       single owner of the BACnet socket; RPM reads, writes, schedules
  points.py       the 35 points that matter, with real instance numbers
  poller.py       poll loop; sequential by default, `poll_concurrency` above 1
  cache.py        last-known state, with age and staleness as first-class ideas
  store.py        SQLite intent: holidays, groups, exceptions, users, audit
  schedules.py    group + override resolution, BACnet conversion
  holidays.py     fixed / range / floating rules -> calendar entries
  reconciler.py   pushes intent onto devices, detects drift
  zones.py        resolves a device's zone: config seeds it, the database owns it
  weather.py      public outdoor conditions, key-free, every failure non-fatal
  auth.py         scrypt passwords, server-side sessions, role checks
  api.py          HTTP surface
  ui/
    layout.py     shared shell, CSS, activity icons, escaping
    pages.py      dashboard, device, zones, schedules, holidays, system, users
    routes.py     page routes; render only, mutations go via the JSON API
  tenant_page.py  the mobile bypass page and the login form
  passkeys.py     WebAuthn registration and step-up verification
  passkey_js.py   the browser half, shared by both interfaces
  truportal.py    async SOAP driver for the access panel: doors and lighting
  useradmin.py    CLI for bootstrapping, recovery and bulk import
tools/
  discover.py     dump every object on a device to JSON (commissioning aid)
  probe.py        read-only check of the points the app depends on
  write_test.py   which points accept writes; records, writes, reverts, verifies
  sim_tc500a.py   virtual TC500A, for developing with no hardware
  capture_schedules.py  read every device's live weekly schedule before it is
                        overwritten; the devices are the only copy
  correlate.py    does suite A's setpoint move suite B's temperature? lagged
                  correlation and event study over the reading table
  test_roles.py   authorisation matrix
  test_proxy.py   login throttle keys on the real client, not the proxy
  test_passkeys.py  passkey security properties, against a software authenticator
  test_passwords.py one-time passwords: generated, forced change, single use
  test_pages.py     renders every page and RUNS its JavaScript in node's vm
  test_stepup.py    the Face ID step-up runs when the server asks; runs the
                    real browser JS in node against the real 401
  test_concurrency.py  models the poll cycle against poll_concurrency
  test_schedules.py an empty day means Schedule_Default, not "closed"
  test_lighting_guard.py  what a lighting button does at every hour of the day
  test_faults.py    bacpypes3 faults derive from BaseException, not Exception
  test_history.py   sampling rate, NULL vs 0.0, a dark device is absent
  test_setpoint_log.py  a dropped point must not forge an occupant adjustment
  devices_from_csv.py  a spreadsheet of thermostats -> the devices: block
  truportal_soap.py    raw SOAP calls, for exploring the panel
deploy/
  DEPLOY.md       the macOS traps, in the order they bite
  backup.sh       consistent snapshot of database + config; verifies its output
  cloudflared-config.yml  the tunnel's ingress, one hostname to loopback
  *.plist         LaunchDaemons for the gateway and the nightly backup
```

## Developing without hardware

```bash
.venv/bin/python tools/sim_tc500a.py --address 192.168.1.10:47809 --instance 2001
```

Then add it to `devices.yaml`. The simulator mirrors the real object map,
including the quirk that the device writes an explicit `00:00` entry on closed
days rather than leaving a day empty.

> One caveat: bacpypes3's `match_date_range` compares raw tuples with no wildcard
> handling, so an all-wildcard `effectivePeriod` — which is what real hardware
> reports — never matches and schedule evaluation returns `None`. The simulator
> uses a wide concrete range instead. Read paths must still expect wildcards.

## Deployment notes

**It survives a reboot**, which is the property everything else here depends on.
The gateway, the nightly backup and the tunnel all run as LaunchDaemons, and the
machine comes back with nothing typed at it:

```
kern.boottime                  Mon Aug  3 20:59:49
bms.bacnet: BACnet bound ...   2026-08-03 21:00:02
```

Thirteen seconds, unattended. Four settings make that true, and each is a
distinct way it otherwise fails:

- **FileVault off.** If enabled, an unattended reboot leaves the disk locked and
  the machine never rejoins the network — it is up, and the building is not.
  Decide deliberately: off is right for a controls host in a locked room and
  wrong for anything that leaves the building.
- `sudo pmset -a sleep 0 disablesleep 1 autorestart 1 standby 0 powernap 0`.
  `autorestart` is the one that matters, since it covers the power cut you did
  not schedule.
- **LaunchDaemons, not LaunchAgents.** Daemons start without a login; agents wait
  for a console session that an unattended machine will never get.
- **Automatic macOS updates off** (`AutomaticallyInstallMacOSUpdates = 0`), or an
  unattended upgrade stalls at a setup screen and takes the building offline.
  Checking for updates is fine; installing them while nobody is looking is not.

The nightly backup is the standing evidence that the second daemon works: it has
run every night since the daemons were installed, each run verifying its own
output rather than assuming it. `deploy/DEPLOY.md` has the macOS traps in the
order they bite.

**Networking.** BACnet has no authentication or encryption whatsoever, and the
TC500A honours `device-communication-control` and `reinitialize-device` from
anyone who can reach it. Anyone on the same network can reboot every thermostat
in the building.

Put the thermostats on their **own VLAN**, with a dedicated SSID mapped to it and
no inter-VLAN routing except to the gateway host. Note that a separate *IP
subnet* on a shared VLAN is not isolation — anything on that L2 can simply add an
address in your range and reach the devices. A MAC ACL controls which stations
may *associate*; it does not control who can reach them afterwards. Only the VLAN
boundary does that.

The gateway then sits dual-homed: one interface on the control VLAN (pinned via
`bacnet.address`), one on the normal LAN. Do not bind this application to a
public interface — it refuses `0.0.0.0` on startup.

**Remote access.** Tenants will not install a VPN client, so anything they use
needs a publicly trusted certificate. An outbound-only tunnel suits this topology
better than opening a port: the gateway bridges to equipment that has no
authentication of its own, so there should be nothing inbound to attack.

This building runs **Cloudflare Tunnel** — `cloudflared` as a third LaunchDaemon
starting at boot beside the gateway, with `deploy/cloudflared-config.yml` mapping
one hostname to `127.0.0.1:8237` and returning 404 for everything else. The
gateway itself still binds loopback only, so the tunnel is the only path in and
there is no listening port to find by scanning the building's address.

Once TLS terminates in front:

```yaml
secure_cookies: true                  # AFTER https works, never before
behind_proxy: true                    # only then is the client-IP header trusted
client_ip_header: cf-connecting-ip    # or x-forwarded-for
```

Set `secure_cookies` *after* HTTPS is working. Enabled on plain HTTP, the browser
accepts the cookie and never sends it back, so login appears to succeed and
silently does not stick.

`behind_proxy` matters more than it looks. Behind a proxy every request arrives
from `127.0.0.1`, so a login throttle keyed on that would put every failed login
in one bucket and let eight bad passwords lock out the whole building. The
client-IP header is trusted *only* when this is set — believing it
unconditionally would be worse than not having it, since a direct caller could
forge a fresh address per attempt and never be throttled. `tools/test_proxy.py`
asserts both directions.

An isolated VLAN needs no internet: clock sync comes from the gateway over
BACnet, and firmware is applied at commissioning time before the device moves
onto the control network.

## Hardware tested

| Device | Status |
|---|---|
| Honeywell TC500A-N, firmware `01.01.16.00` | ✅ 16 units, verified end to end |
| Interlogix TruPortal (doors, outputs, action triggers) | ✅ verified end to end — door unlock, relock and lighting triggers exercised physically, not inferred from a 200 |
| Other TC500A variants (`-W`, MS/TP) | ❔ untested. MS/TP needs a different transport: `bacpypes3` 0.0.106 has no MS/TP link layer, so it would take a BACnet router and `address: "2:5"` rather than a code change |
| Anything else | ❌ not supported yet |

`tools/discover.py` will dump any BACnet device's object map, so it is a
reasonable starting point for adapting this to other equipment.

### MS/TP over the old LonWorks wiring — ruled out at this building

**Not viable at 16400 Ventura.** The existing LonWorks cabling is home-run stars
with no terminators anywhere, confirmed by the person who supervised its
installation. RS-485 needs a single linear daisy chain; a star of spurs is the
one topology it cannot be talked into. Reusing that wire would mean pulling new
wire, at which point the wire is not being reused.

Multi-port RS-485 repeater hubs do exist, which turn each spur into its own
terminated segment. For sixteen home runs that is several industrial hubs, their
power supplies and the labour to land and terminate every leg — against a box of
spare access points that cost nothing and go in this afternoon. It is the wrong
trade here.

The rest of this section is kept for a future building, or in case someone
proposes this again.

Buildings converted from LonWorks often still have twisted pair running to every
thermostat, and the TC500A does speak BACnet MS/TP (Config → Connection → BACnet
MS/TP; it auto-detects baud). Before anyone plans around that, four things
determined by measurement rather than optimism:

- **`bacpypes3` has no MS/TP link layer.** Version 0.0.106 ships `ipv4`, `ipv6`
  and `sc` only. This gateway cannot drive an RS-485 segment directly, and that
  is not a small patch.
- **It does not need to.** A BACnet MS/TP-to-IP router puts the segment on the IP
  network, and `bacpypes3` addresses devices behind it natively:
  `Address("2:5")` parses as `RemoteStation 2:5`. So `address: "2:5"` in
  `devices.yaml` reaches MS/TP station 5 on network 2 **with no code changes** —
  the transport problem is solved by buying a router, not by writing one.
- **The TC500A-N cannot do both at once**, and its BACnet/IP is Wi-Fi only. Any
  unit moved to MS/TP leaves the wireless network entirely. A mixed fleet is
  fine — the gateway would simply have some devices addressed by IP and some by
  `network:mac`.
- **Polarity is the least of the wiring risks.** RS-485 is polarity sensitive and
  LonWorks FT-10 was not, but that is a consistency problem: get it backwards and
  the device is silent, so swap the pair. The risks that actually sink these
  conversions, in order:
  1. **Topology.** FT-10 is free topology — stars, T-taps and spurs are all legal.
     RS-485 requires a single linear daisy chain, 120 Ω at the two physical ends,
     and stubs of inches. Home runs to a panel will not work reliably no matter
     how carefully they are landed. **Trace the existing runs first** — this is
     the question that decides it, and at this building the answer was stars, so
     the other three points never got a chance to matter.
  2. **No signal common.** FT-10 is transformer-coupled two-wire, so no reference
     conductor was pulled. RS-485 needs receivers to stay inside a -7 V to +12 V
     common-mode window, usually satisfied through shared building ground, but
     not guaranteed across separate panels.
  3. **Unshielded pair beside contactors.** Workable, helped considerably by
     running the segment slower.

The honest summary: polarity is trivial, topology decides it, and the gateway
needs a router appliance either way. Here topology decided it — the answer is
more access points.

## Roadmap

Delivered since this list was written, though not the way it was planned:

- [x] **Access control** — the building already had an Interlogix TruPortal
      panel, so it was integrated over SOAP rather than replaced. Tenants unlock
      doors from a phone behind a passkey assertion
- [x] **Lighting** — as momentary triggers on that same panel, not the BACnet
      relay module below

Both arrived by integrating what was in the building rather than by buying the
hardware originally specified, which is the cheaper answer and a worse fit for
scheduling: TruPortal triggers are fire-and-forget, so lighting does **not**
inherit the schedule groups, holiday calendars and reconciler that HVAC uses.
That was the whole argument for a BACnet relay, and it survives.

The near-term work is a **driver abstraction** — extracting the TC500A-specific
code behind a device interface so the scheduling, holiday and reconciliation
layers become device-agnostic. Most of what is left depends on it.

- [ ] `drivers/` split, with the scheduling layer dealing in occupancy states
      rather than BACnet objects
- [ ] **Scheduled lighting**, via a BACnet/IP relay module, so lighting inherits
      the poller, schedule groups, holiday calendars, reconciler and roles the
      way HVAC already does
- [ ] A **tenant temporary setpoint**, writing the thermostat's own occupant
      offset points rather than its operational setpoints — pending confirmation
      that they accept a network write at all
- [ ] **Badge-driven comfort**: first badge-in on a weekend starts that suite's
      HVAC and lights; last badge-out plus a timeout releases them
- [ ] Delayed-start pre-cooling ("be cool by 2pm" rather than "start now")
- [ ] A devices page — adding or re-addressing a thermostat is still a config
      edit and a restart, which is defensible for hardware but not for much else
- [ ] Per-holiday occupancy states on one device (the device has ten calendar
      objects; only one is currently used)

Access control integrates with a listed, purpose-built controller rather than
driving Wiegand and door relays directly. Door hardware on egress paths is
life-safety territory with UL 294 and NFPA 101 implications, and the controller
must keep working when this application is down — it does, and this application
is only ever another client of it. If the TruPortal is ever replaced, the
successor wants a publicly documented API with no NDA or partner fee; Axis
A1210/A1610 over VAPIX was the candidate before the existing panel made the
question moot.

## Contributing

Issues and pull requests are welcome, particularly:

- **Other BACnet thermostats.** The hard part of this project was establishing
  what the hardware actually does. A `tools/discover.py` dump from a different
  model is genuinely useful even without code.
- **Corrections.** If something here contradicts your hardware, say so — the
  vendor documentation already contradicts mine.

Running the tests needs a thermostat or the simulator plus a running gateway:

```bash
.venv/bin/python tools/sim_tc500a.py --address 192.168.1.10:47809 --instance 2001
.venv/bin/python -m bms --config config/devices.yaml

BMS_ADMIN=herm:secret BMS_MANAGER=bldgmgr:secret BMS_TENANT=suite301:secret \
    .venv/bin/python tools/test_roles.py
```

Never commit `config/devices.yaml`, `data/`, `tools/discovery.json`, or vendor
PDFs — all are gitignored, and all contain either credentials or a real
building's addressing.

Everything else here is deliberately generic: `192.168.10.x` and
`controls.example.com` in the documentation, the examples and the test fixtures
are placeholders, not this building. Keep it that way when editing them. A
published hostname is not a secret, but it does name the endpoint that the
access policy in front of it is the only thing guarding, and there is no reason
for a public repository to point at it.

## Security

BACnet is unauthenticated by design and this software controls physical
equipment. If you find a vulnerability, please report it privately via GitHub
Security Advisories rather than opening a public issue.

Known and accepted limitations, documented rather than hidden:

- The gateway trusts anything that can reach its port. It binds loopback only,
  refuses to bind `0.0.0.0`, and expects an authenticating layer in front — a
  tunnel or a VPN. Exposed directly it has no network-level defence at all.
- **There is no rate limiting in the application beyond login attempts.** A
  deployment can add one at the edge, and this building does, but that protects
  the deployment rather than the software: anyone running this without a proxy
  in front has an unthrottled API.
- Session cookies are only `Secure` when `secure_cookies: true` is set, which
  requires serving over HTTPS.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution and
trademark information.

Honeywell, TC500A, Axis and Ruckus are trademarks of their respective owners.
This project is not affiliated with or endorsed by any of them. Vendor
documentation is proprietary and is deliberately not included in this
repository — only findings derived from testing hardware.
