#!/usr/bin/env python3
"""Firing a lighting action while the lights are already on must do nothing.

`ExecuteSystemActionMap` bypasses the action map's own conditions -- established
by testing against the panel, twice. On TruPortal the condition "only when the
lighting schedule is not in effect" is evaluated when the physical input fires
the trigger, and skipped entirely when the SOAP call invokes it. So the guard
that stops the trigger firing during the working day does not stop us.

That matters because the action is a *pulse*: it drives the relay on for its
duration and then drives it **off**. Fired at 11am while the schedule already has
the floor lit, the damage is not the pulse -- it is the trailing edge. Ten
minutes later the corridor goes dark in the middle of the afternoon, and pressing
the button again restarts the same countdown.

So the condition the panel would have applied is applied on this side, from the
only evidence the API offers: the outputs the action drives are already on.

    .venv/bin/python tools/test_lighting_guard.py
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import yaml  # noqa: E402

import bms.api as api_mod  # noqa: E402
from bms.api import create_app  # noqa: E402
from bms.auth import AuthStore  # noqa: E402
from bms.config import load  # noqa: E402
from bms.store import Store  # noqa: E402
from bms.truportal import LiveStatus, TruPortalError  # noqa: E402

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {label}")


class Trig:
    def __init__(self, tid, name, seconds, outputs):
        self.id, self.name = tid, name
        self.duration_seconds, self.outputs = seconds, outputs
        self.enabled, self.self_firing = True, False

    @property
    def duration_text(self):
        return f"{(self.duration_seconds or 0) // 60} minutes"


class Panel:
    """Stand-in for the real driver. `outputs` is what the relays read now."""

    def __init__(self, outputs, fail_status=False):
        self.outputs = dict(outputs)
        self.fail_status = fail_status
        self.fired: list[int] = []

    async def start(self): pass
    async def stop(self): pass

    async def inventory(self, refresh=False):
        return {"doors": [], "outputs": [], "triggers": [
            Trig(6, "Floor 3", 600, (3,)),
            Trig(12, "Maintenance", 6 * 3600, (3, 4)),
        ]}

    async def status(self):
        if self.fail_status:
            raise TruPortalError("panel unreachable")
        return LiveStatus(outputs=self.outputs)

    async def execute_trigger(self, tid):
        self.fired.append(tid)


async def fire(panel, trigger_id=6):
    raw = yaml.safe_load(open("config/devices.example.yaml"))
    raw["devices"] = []
    raw["truportal"] = {
        "enabled": True, "host": "10.0.0.1", "username": "u", "password": "p",
        "doors": [], "lighting_triggers": [
            {"id": 6, "zone": "*", "role": "tenant"},
            {"id": 12, "zone": "*", "role": "manager"},
        ],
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
    s.close()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t", follow_redirects=False) as c:
        await c.post("/login", data={"username": "m", "password": "password1234"})
        r = await c.post(f"/lighting/{trigger_id}")
        return r.status_code, r.json()


async def main() -> int:
    print("=== the schedule already has the floor lit ===")
    panel = Panel({3: 1})
    status, body = await fire(panel)
    check(status == 200, f"the request succeeds ({status}) rather than erroring")
    check(body.get("already_on") is True, "it reports already_on")
    check(panel.fired == [], "and the pulse was NOT sent — no trailing edge to darken the floor")

    print("\n=== after hours, the relay is off ===")
    panel = Panel({3: 0})
    status, body = await fire(panel)
    check(status == 200 and body.get("already_on") is False, "the pulse is sent")
    check(panel.fired == [6], "exactly once")

    print("\n=== a multi-output action needs ALL of them on to count as lit ===")
    panel = Panel({3: 1, 4: 0})
    status, body = await fire(panel, trigger_id=12)
    check(panel.fired == [12], "half-lit still fires, rather than leaving a dark half")

    panel = Panel({3: 1, 4: 1})
    await fire(panel, trigger_id=12)
    check(panel.fired == [], "fully lit does not")

    print("\n=== the panel cannot be asked ===")
    panel = Panel({3: 1}, fail_status=True)
    status, body = await fire(panel)
    check(panel.fired == [6],
          "it fires anyway — someone in an unlit stairwell is worse than "
          "lights that switch off later")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
