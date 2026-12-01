#!/usr/bin/env python3
"""Zone-wide schedule assignment and timed occupancy.

A floor changes schedule as one event -- a tenant moves out and twelve suites go
dark together. Doing that a device at a time is tedious and easy to leave half
finished, which is what had happened on floor 2: all twelve suites had been moved
into the `floor-2` zone, but six of them were on no schedule group at all. An
unassigned device is not a closed one -- the reconciler leaves its weeklySchedule
alone, so it keeps running whatever its touchscreen last held.

The trap under test is day overrides. They resolve *over* the group, so a suite
carrying one keeps opening on that day no matter which group it is given. Suite
205 had a Monday 05:45-19:00 override that would have reopened it on a Vacant
schedule, with the page reporting success.

Showings and contractors go through a timed bypass instead, because it ends by
itself. An empty suite somebody forgot to close again is the failure that costs
money here.

    .venv/bin/python tools/test_zone_actions.py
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

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")


class FakeBacnet:
    """Records writes; one device refuses, the way a Wi-Fi mesh does."""

    def __init__(self) -> None:
        self.writes: list[tuple[int, str, float]] = []
        self.unreachable: set[int] = set()

    async def start(self): pass
    async def stop(self): pass

    async def write_point(self, device, point, value):
        if device.device_id in self.unreachable:
            raise api_mod.DeviceUnreachable(f"{device.name}: timeout")
        self.writes.append((device.device_id, point.key, value))

    async def read_points(self, device):
        return {}

    async def read_points_timed(self, device):
        return {}, 0.0


def build(devices):
    raw = yaml.safe_load(open("config/devices.example.yaml"))
    raw["devices"] = [
        {"device_id": d, "name": f"Suite {d}", "address": f"10.0.0.{d % 250}",
         "zone": f"suite-{d}"} for d in devices
    ]
    raw["public_origin"] = ""
    raw["secure_cookies"] = False
    raw["truportal"] = {"enabled": False}
    cfgp = pathlib.Path(tempfile.mkdtemp()) / "d.yaml"
    cfgp.write_text(yaml.safe_dump(raw)); cfgp.chmod(0o600)

    panel = FakeBacnet()
    real = api_mod.BacnetClient
    api_mod.BacnetClient = lambda *a, **k: panel
    try:
        db = pathlib.Path(tempfile.mkdtemp()) / "t.db"
        app = create_app(load(cfgp), str(db))
    finally:
        api_mod.BacnetClient = real

    store = Store(db)
    AuthStore(store).create_user("m", "password1234", "manager", "M", must_change=False)
    return app, store, panel


async def call(app, method, path, body=None, *, user="m"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t", follow_redirects=False) as c:
        await c.post("/login", data={"username": user, "password": "password1234"})
        r = await c.request(method, path, json=body)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, None


async def main() -> int:
    DEVS = [201, 205, 207]

    print("=== a Vacant group can be created, and is closed all week ===")
    app, store, _ = build(DEVS)
    code, out = await call(app, "POST", "/groups/seed-defaults")
    vacant = next((g for g in store.groups() if g["name"] == "Vacant"), None)
    check(vacant is not None, "seed-defaults now includes 'Vacant'")
    check(all(not any(t["state"] == 0 for t in vacant["week"][d]) for d in range(1, 8)),
          "it is never occupied on any day")

    print("\n=== a group can be created from scratch, closed by default ===")
    code, out = await call(app, "POST", "/groups",
                           {"name": "Showings", "description": "", "week": {}})
    check(code == 201, f"POST /groups accepted (HTTP {code})")
    made = next((g for g in store.groups() if g["name"] == "Showings"), None)
    check(made is not None and all(made["week"][d] == [{"time": "00:00", "state": 1}]
                                   for d in range(1, 8)),
          "an omitted day is written as explicitly closed, not left empty")
    code, _ = await call(app, "POST", "/groups",
                         {"name": "showings", "description": "", "week": {}})
    check(code == 409, f"a duplicate name is refused regardless of case (HTTP {code})")
    code, _ = await call(app, "POST", "/groups",
                         {"name": "Bad", "week": {1: [{"time": "99:99", "state": 0}]}})
    check(code == 400, f"an invalid time is refused (HTTP {code})")

    print("\n=== assigning a zone moves every device in it ===")
    app, store, _ = build(DEVS)
    await call(app, "POST", "/groups/seed-defaults")
    vid = next(g["id"] for g in store.groups() if g["name"] == "Vacant")
    for d in DEVS:
        await call(app, "PUT", f"/devices/{d}/zone", {"zone": "floor-2"})
    code, out = await call(app, "PUT", f"/zones/floor-2/schedule-group/{vid}")
    check(code == 200 and sorted(out["devices"]) == DEVS,
          f"all three assigned in one call ({out and out.get('devices')})")
    check(all(store.group_for_device(d) == vid for d in DEVS),
          "and the store agrees for every one")

    print("\n=== a day override is reported, because it defeats the group ===")
    app, store, _ = build(DEVS)
    await call(app, "POST", "/groups/seed-defaults")
    vid = next(g["id"] for g in store.groups() if g["name"] == "Vacant")
    for d in DEVS:
        await call(app, "PUT", f"/devices/{d}/zone", {"zone": "floor-2"})
    # Suite 205's real Monday override.
    await call(app, "PUT", "/devices/205/schedule-override/1",
               {"transitions": [{"time": "05:45", "state": 0}, {"time": "19:00", "state": 1}]})
    code, out = await call(app, "PUT", f"/zones/floor-2/schedule-group/{vid}")
    check(out["still_open_on"] == [{"device_id": 205, "day": 1}],
          f"205's Monday is reported back ({out['still_open_on']})")
    check(store.day_overrides(205).get(1) is not None,
          "and is NOT silently removed -- somebody put it there on purpose")

    print("\n=== ...and cleared only when asked ===")
    code, out = await call(
        app, "PUT", f"/zones/floor-2/schedule-group/{vid}?clear_day_overrides=true")
    check(out["day_overrides_cleared"] == [{"device_id": 205, "day": 1}],
          "the clear is reported")
    check(not store.day_overrides(205), "and the override is gone")
    check(out["still_open_on"] == [], "nothing is left opening against the group")

    print("\n=== temporary occupancy reaches every suite, and is timed ===")
    app, store, panel = build(DEVS)
    for d in DEVS:
        await call(app, "PUT", f"/devices/{d}/zone", {"zone": "floor-2"})
    code, out = await call(app, "POST", "/zones/floor-2/bypass", {"minutes": 180})
    check(sorted(out["devices"]) == DEVS, "all three bypassed")
    dur = [w for w in panel.writes if w[1] == "bypass_duration_cfg"]
    check(len(dur) == 3 and all(w[2] == 180.0 for w in dur),
          "the duration config point is written on each -- the device ignores "
          "bypass_minutes for duration")
    check(all(w[2] == 1 for w in panel.writes if w[1] == "bypass_enable"),
          "and each is enabled")

    print("\n=== an unreachable suite does not fail the others ===")
    app, store, panel = build(DEVS)
    panel.unreachable = {205}
    for d in DEVS:
        await call(app, "PUT", f"/devices/{d}/zone", {"zone": "floor-2"})
    code, out = await call(app, "POST", "/zones/floor-2/bypass", {"minutes": 60})
    check(code == 200, f"still a 200, not a 503 (HTTP {code})")
    check(sorted(out["devices"]) == [201, 207] and
          [f["device_id"] for f in out["failed"]] == [205],
          f"two started, 205 reported failed ({out})")

    print("\n=== zone-wide actions refuse a typo rather than doing nothing ===")
    app, store, _ = build(DEVS)
    await call(app, "POST", "/groups/seed-defaults")
    vid = next(g["id"] for g in store.groups() if g["name"] == "Vacant")
    code, _ = await call(app, "POST", "/zones/flor-2/bypass", {"minutes": 60})
    check(code == 404, f"bypass on a misspelled zone is a 404 (HTTP {code})")
    code, _ = await call(app, "PUT", f"/zones/flor-2/schedule-group/{vid}")
    check(code == 404, f"assignment on a misspelled zone is a 404 (HTTP {code})")
    code, _ = await call(app, "PUT", "/zones/*/schedule-group/%d" % vid)
    check(code == 400, f"the wildcard is refused (HTTP {code})")

    print("\n=== a tenant cannot condition a floor ===")
    app, store, _ = build(DEVS)
    AuthStore(store).create_user("t", "password1234", "tenant", "T",
                                 zones=["floor-2"], must_change=False)
    for d in DEVS:
        await call(app, "PUT", f"/devices/{d}/zone", {"zone": "floor-2"})
    code, _ = await call(app, "POST", "/zones/floor-2/bypass", {"minutes": 60}, user="t")
    check(code in (401, 403), f"tenant refused zone bypass (HTTP {code})")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
