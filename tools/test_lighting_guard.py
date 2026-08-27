#!/usr/bin/env python3
"""What a lighting button must do, at every hour of the day.

`ExecuteSystemActionMap` bypasses the action map's own conditions -- established
by testing against the panel, twice. Trigger 7 carries `QryScheduleInWindow /
QryIsNot / EntityID 2`: fire only while the "Lights 3rd Floor" schedule is not in
effect. The panel evaluates that when the wall button fires the trigger and skips
it entirely for a SOAP call, so the guard protecting the button does not protect
us. We apply the same condition here, read from the panel's own configuration.

Three cases, and the middle one is why relay state is not the evidence:

* **During the working day** the schedule has the floor lit. The action is a
  *pulse*: it drives the relay on and, at the end of its duration, off -- against
  a schedule that wanted it on for hours yet. The harm is the trailing edge.

* **After hours a second press must still fire.** The relay is on, but our own
  pulse put it there, and an energised relay looks identical either way. Reading
  relay state instead of the schedule means the press is swallowed and the
  corridor goes dark mid-countdown, on someone who is standing in it.

* **In the pulse-length window before the schedule opens**, a pulse started at
  07:25 ends at 07:35 -- after the schedule's one-shot `CmdOutputOn` at 07:30,
  which is never re-asserted. The trailing edge would darken the corridor until
  the next morning. Executing the schedule's own map instead gives a steady on.

    .venv/bin/python tools/test_lighting_guard.py
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import yaml  # noqa: E402

import bms.api as api_mod  # noqa: E402
from bms.api import create_app  # noqa: E402
from bms.auth import AuthStore  # noqa: E402
from bms.config import load  # noqa: E402
from bms.store import Store  # noqa: E402
from bms.truportal import LiveStatus, Schedule, ScheduleGroup, TruPortalError  # noqa: E402

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {label}")


# "Lights 3rd Floor": weekdays 07:30-19:29, as the panel actually holds it.
WEEKDAYS = ScheduleGroup(days=(0, 1, 2, 3, 4), slots=((7 * 60 + 30, 19 * 60 + 29),),
                         holiday_group_ids=())
SCHEDULE = Schedule(id=2, name="Lights 3rd Floor", groups=(WEEKDAYS,))
HOLIDAY_SCHEDULE = Schedule(
    id=2, name="Lights 3rd Floor",
    groups=(ScheduleGroup(days=WEEKDAYS.days, slots=WEEKDAYS.slots, holiday_group_ids=(1,)),),
)

WEDNESDAY = "2026-08-26"


class Trig:
    def __init__(self, tid, name, seconds, outputs=(), *, guarded=None, driven=None,
                 turns_on=()):
        self.id, self.name = tid, name
        self.duration_seconds, self.outputs = seconds, outputs
        self.enabled, self.self_firing = True, False
        self.guarded_by_schedule, self.driven_by_schedule = guarded, driven
        self.turns_on = turns_on

    @property
    def duration_text(self):
        return f"{(self.duration_seconds or 0) // 60} minutes"


class Panel:
    """Stand-in for the real driver. `outputs` is what the relays read now."""

    def __init__(self, outputs=None, *, fail_inventory=False, schedule=SCHEDULE,
                 with_drive_map=True, steady_does_nothing=False):
        self.outputs = dict(outputs or {})
        self.fail_inventory = fail_inventory
        self.schedule = schedule
        self.with_drive_map = with_drive_map
        self.steady_does_nothing = steady_does_nothing
        self.fired: list[int] = []

    async def start(self): pass
    async def stop(self): pass

    async def inventory(self, refresh=False):
        if self.fail_inventory:
            raise TruPortalError("panel unreachable")
        triggers = [Trig(7, "Remote 3rd Floor Lights", 600, (42,), guarded=2)]
        if self.with_drive_map:
            triggers.append(Trig(3, "Lights 3rd Floor", 1, driven=2, turns_on=(42,)))
        return {"doors": [], "outputs": [], "triggers": triggers,
                "schedules": {self.schedule.id: self.schedule}}

    async def status(self):
        return LiveStatus(outputs=self.outputs)

    async def execute_trigger(self, tid):
        self.fired.append(tid)
        if tid == 3 and not self.steady_does_nothing:
            self.outputs[42] = 1


async def fire(panel, when: str, trigger_id: int = 7):
    raw = yaml.safe_load(open("config/devices.example.yaml"))
    raw["devices"] = []
    raw["truportal"] = {
        "enabled": True, "host": "10.0.0.1", "username": "u", "password": "p",
        "doors": [], "lighting_triggers": [{"id": 7, "zone": "*", "role": "tenant"}],
    }
    cfgp = pathlib.Path(tempfile.mkdtemp()) / "d.yaml"
    cfgp.write_text(yaml.safe_dump(raw)); cfgp.chmod(0o600)

    real = api_mod.TruPortal
    api_mod.TruPortal = lambda *a, **k: panel
    try:
        db = pathlib.Path(tempfile.mkdtemp()) / "t.db"
        app = create_app(load(cfgp), str(db))
    finally:
        api_mod.TruPortal = real

    s = Store(db)
    AuthStore(s).create_user("m", "password1234", "manager", "M", must_change=False)

    # Only api.py's `datetime.now()` is redirected; the schedule arithmetic in
    # bms.truportal keeps the real class.
    moment = datetime.fromisoformat(f"{WEDNESDAY} {when}")

    class FrozenClock:
        @staticmethod
        def now():
            return moment

    real_dt = api_mod.datetime
    api_mod.datetime = FrozenClock
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t", follow_redirects=False) as c:
            await c.post("/login", data={"username": "m", "password": "password1234"})
            r = await c.post(f"/lighting/{trigger_id}")
            return r.status_code, r.json()
    finally:
        api_mod.datetime = real_dt


async def main() -> int:
    print("=== 11:00, the schedule has the floor lit ===")
    panel = Panel({42: 1})
    status, body = await fire(panel, "11:00")
    check(status == 200, f"the request succeeds ({status}) rather than erroring")
    check(body.get("already_on") is True, "it reports already_on")
    check(panel.fired == [], "the pulse was NOT sent — no trailing edge to darken the floor")

    print("\n=== 21:00, after hours, the relay is off ===")
    panel = Panel({42: 0})
    status, body = await fire(panel, "21:00")
    check(status == 200 and body.get("already_on") is False, "the pulse is sent")
    check(panel.fired == [7], "exactly once, on the tenant's own trigger")

    print("\n=== 21:05, pressed again while our own pulse is still running ===")
    panel = Panel({42: 1})          # energised by the previous press, not the schedule
    status, body = await fire(panel, "21:05")
    check(panel.fired == [7],
          "it fires again and restarts the countdown, rather than leaving someone "
          "in the dark when the first pulse expires")

    print("\n=== 07:25, a 10-minute pulse would outlive the 07:30 schedule ===")
    panel = Panel({42: 0})
    status, body = await fire(panel, "07:25")
    check(panel.fired == [3], "the schedule's own map is executed, not the pulse")
    check(body.get("steady") is True, "and it reports a steady on")
    check(panel.outputs[42] == 1, "the relay is on, with no trailing edge to come")

    print("\n=== 06:00, far enough out that the pulse ends before 07:30 ===")
    panel = Panel({42: 0})
    status, body = await fire(panel, "06:00")
    check(panel.fired == [7], "an ordinary pulse")

    print("\n=== 07:25, but no map drives that output from the schedule ===")
    panel = Panel({42: 0}, with_drive_map=False)
    status, body = await fire(panel, "07:25")
    check(panel.fired == [7], "it pulses anyway rather than leaving the corridor dark")

    print("\n=== 07:25, but executing the map left the relay off ===")
    panel = Panel({42: 0}, steady_does_nothing=True)
    status, body = await fire(panel, "07:25")
    check(panel.fired == [3, 7],
          "it notices and falls back to the pulse, so the person still gets light")
    check(body.get("steady") is False, "and reports the pulse, not the steady on")

    print("\n=== 11:00, but the schedule defers to a holiday group ===")
    panel = Panel({42: 1}, schedule=HOLIDAY_SCHEDULE)
    status, body = await fire(panel, "11:00")
    check(panel.fired == [7],
          "holidays are not evaluated here, so it fires rather than guessing")

    print("\n=== the panel cannot be asked ===")
    panel = Panel({42: 1}, fail_inventory=True)
    status, body = await fire(panel, "11:00")
    check(panel.fired == [7],
          "it fires anyway — someone in an unlit stairwell is worse than "
          "lights that switch off later")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
