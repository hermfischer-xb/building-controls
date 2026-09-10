#!/usr/bin/env python3
"""Check that Standby is held below occupied, and never while a tenant is adjusting.

Standby is the pre-cool state, and its useful value is a relationship rather than
a number: one degree below the occupied setpoints. Written once it goes stale the
moment anyone moves an occupied setpoint. Suite 201 proved that inside two days --
set to 67/75 against occupied 68/76 on 2026-09-08, and by the 10th its occupied
cooling setpoint was 69 while Standby still read 75, six degrees above. A pre-cool
there could never have called for cooling and nothing would have reported it.

The guard matters more than the correction. A setpoint write makes these
thermostats drop the occupant's own adjustment; on 2026-09-08 one script cleared
the sliders in eleven suites at once. That was a single event. This code runs
every reconcile, so the same mistake would wipe a tenant's setting over and over
for as long as they kept trying to use it.

    .venv/bin/python tools/test_standby_tracking.py
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bms.points import SETPOINT_LIMITS, SetpointStatus  # noqa: E402
from bms.reconciler import DeviceResult, Reconciler  # noqa: E402
from bms.store import Store  # noqa: E402

DEV = types.SimpleNamespace(device_id=201, name="Suite 201", address="10.0.0.1",
                            zone="floor-2")

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")


class FakeClient:
    def __init__(self) -> None:
        self.writes: list[tuple[str, float]] = []

    async def write_point(self, device, point, value):
        self.writes.append((point.key, value))


def build(store, offset):
    cfg = types.SimpleNamespace(standby_offset_f=offset, devices=[DEV],
                                outdoor_weather=types.SimpleNamespace(
                                    enabled=False, zip_code=None, country="us",
                                    latitude=None, longitude=None))
    zones = types.SimpleNamespace(of=lambda d: d.zone)
    client = FakeClient()
    return Reconciler(cfg, client, store, zones), client


async def run(store, offset, actual):
    rec, client = build(store, offset)
    result = DeviceResult(device_id=201, name="Suite 201")
    await rec._track_standby(DEV, result, "system", actual)
    return client.writes, result


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(pathlib.Path(tmp) / "t.db"))

        print("=== drift is corrected to one degree below occupied ===")
        # Suite 201 exactly as it stood on 2026-09-10.
        writes, res = asyncio.run(run(store, 1.0, {
            "occ_heat_sp": 69.0, "occ_cool_sp": 69.0,
            "standby_heat_sp": 66.0, "standby_cool_sp": 75.0,
            "setpoint_status": int(SetpointStatus.OCCUPIED),
        }))
        got = dict(writes)
        check(got.get("standby_cool_sp") == 68.0,
              f"standby cooling pulled 75 -> 68, below occupied 69 (got {got.get('standby_cool_sp')})")
        check(got.get("standby_heat_sp") == 68.0,
              "standby heating set to 68, one below occupied 69")
        check(any("standby_cool_sp" in c for c in res.changed), "reported as a change")

        print("\n=== a suite already correct is left alone ===")
        writes, res = asyncio.run(run(store, 1.0, {
            "occ_heat_sp": 68.0, "occ_cool_sp": 76.0,
            "standby_heat_sp": 67.0, "standby_cool_sp": 75.0,
            "setpoint_status": int(SetpointStatus.OCCUPIED),
        }))
        check(writes == [], "no writes at all")
        check("standby_cool_sp" in res.already_correct, "recorded as already correct")

        print("\n=== NOTHING is written while the occupant is adjusting ===")
        # The whole point. This suite is badly out of line and must still be left
        # alone -- a write here destroys the tenant's slider setting.
        writes, res = asyncio.run(run(store, 1.0, {
            "occ_heat_sp": 69.0, "occ_cool_sp": 69.0,
            "standby_heat_sp": 66.0, "standby_cool_sp": 75.0,
            "setpoint_status": int(SetpointStatus.TEMPORARY),
        }))
        check(writes == [], "no write, even though standby is 6F out of line")
        check(any("occupant" in c for c in res.already_correct),
              "and says why, so it does not read as a silent skip")

        print("\n=== the clamp is respected, and visible ===")
        # 339 runs 62/65. One below cooling is 64, under the 65 floor.
        lo, _ = SETPOINT_LIMITS["standby_cool_sp"]
        writes, _ = asyncio.run(run(store, 1.0, {
            "occ_heat_sp": 62.0, "occ_cool_sp": 65.0,
            "standby_heat_sp": 61.0, "standby_cool_sp": 70.0,
            "setpoint_status": int(SetpointStatus.OCCUPIED),
        }))
        check(dict(writes).get("standby_cool_sp") == lo,
              f"clamped to the {lo:.0f}F floor rather than 64")

        print("\n=== a missing occupied setpoint is skipped, not guessed ===")
        writes, _ = asyncio.run(run(store, 1.0, {
            "occ_cool_sp": 76.0, "standby_cool_sp": 75.0,
            "setpoint_status": int(SetpointStatus.OCCUPIED),
        }))
        check(writes == [], "no heating write when occ_heat_sp was not read")

        print("\n=== the sentinel is not treated as a temperature ===")
        writes, _ = asyncio.run(run(store, 1.0, {
            "occ_heat_sp": 65535.0, "occ_cool_sp": 65535.0,
            "standby_heat_sp": 67.0, "standby_cool_sp": 75.0,
            "setpoint_status": int(SetpointStatus.OCCUPIED),
        }))
        check(writes == [], "65535 does not become a setpoint of 65534")

        print("\n=== every write is auditable ===")
        rows = list(store._conn.execute(
            "SELECT actor, action, target, detail FROM audit WHERE action='reconcile.standby'"))
        check(len(rows) >= 3, f"{len(rows)} reconcile.standby rows written")
        check(all(r[2] == "Suite 201" for r in rows), "each names the suite")
        check(all("derived_from" in (r[3] or "") for r in rows),
              "and records which occupied setpoint it was derived from")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
