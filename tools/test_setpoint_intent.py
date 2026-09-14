#!/usr/bin/env python3
"""Check that stored setpoint intent is applied, attributed, and never lands on a tenant.

Stored intent is how a setpoint is kept rather than written once: the reconciler
re-applies it whenever the device disagrees. It was first used for suite 326 on
2026-09-14 -- the room with the router, switches and the gateway's own Mac mini,
which had begun spending whole nights pinned at its 85F unoccupied setpoint.

Two faults had to be fixed before it could be trusted. It recorded every change as
made by "api", so the audit could not say who asked; and it wrote with no regard
for the occupant, so its first correction could clear a tenant's slider -- the
thing that happened to eleven suites at once on 2026-09-08.

    .venv/bin/python tools/test_setpoint_intent.py
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bms.points import SetpointStatus  # noqa: E402
from bms.reconciler import DeviceResult, Reconciler  # noqa: E402
from bms.store import Store  # noqa: E402

S326 = types.SimpleNamespace(device_id=326, name="Suite 326", address="10.0.0.26", zone="floor-3")
S201 = types.SimpleNamespace(device_id=201, name="Suite 201", address="10.0.0.1", zone="floor-2")

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")


class FakeClient:
    def __init__(self, actual: dict) -> None:
        self.actual, self.writes = actual, []

    async def read_points(self, device):
        return dict(self.actual)

    async def write_point(self, device, point, value):
        self.writes.append((point.key, value))


def run(store, device, actual):
    cfg = types.SimpleNamespace(standby_offset_f=None, devices=[device],
                                outdoor_weather=types.SimpleNamespace(
                                    enabled=False, zip_code=None, country="us",
                                    latitude=None, longitude=None))
    client = FakeClient(actual)
    rec = Reconciler(cfg, client, store, types.SimpleNamespace(of=lambda d: d.zone))
    result = DeviceResult(device_id=device.device_id, name=device.name)
    asyncio.run(rec._reconcile_setpoints(device, result, "system"))
    return client.writes, result


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(pathlib.Path(tmp) / "t.db"))

        print("=== intent records the person who set it ===")
        store.set_setpoint("device", "326", "unocc_cool_sp", 78.0, actor="herm")
        row = store._conn.execute("SELECT updated_by FROM setpoint_intent").fetchone()
        log = store._conn.execute(
            "SELECT actor FROM audit WHERE action='setpoint.set'").fetchone()
        check(row[0] == "herm" and log[0] == "herm", "stored and audited as 'herm', not 'api'")

        print("\n=== an unoccupied suite is corrected, and the log is legible ===")
        writes, res = run(store, S326, {"unocc_cool_sp": 85.0,
                                        "setpoint_status": int(SetpointStatus.UNOCCUPIED)})
        check(writes == [("unocc_cool_sp", 78.0)], f"85 -> 78 written ({writes})")
        d = json.loads(store._conn.execute(
            "SELECT detail FROM audit WHERE action='reconcile.setpoint'").fetchone()[0])
        check(d == {"point": "unocc_cool_sp", "previous": 85.0, "written": 78.0},
              "reconcile.setpoint carries previous and written")

        print("\n=== NOTHING is written while the occupant is adjusting ===")
        writes, res = run(store, S326, {"unocc_cool_sp": 85.0,
                                        "setpoint_status": int(SetpointStatus.TEMPORARY)})
        check(writes == [], "no write, though the device is 7F off intent")
        check(any("deferred" in c and "unocc_cool_sp" in c for c in res.already_correct),
              "and it says what was deferred, rather than passing silently")

        print("\n=== a suite already at intent is left alone, adjusting or not ===")
        for st in (SetpointStatus.OCCUPIED, SetpointStatus.TEMPORARY):
            writes, res = run(store, S326, {"unocc_cool_sp": 78.0, "setpoint_status": int(st)})
            check(writes == [] and not any("deferred" in c for c in res.already_correct),
                  f"{st.name}: no write and nothing reported as deferred")

        print("\n=== device intent does not leak to another suite ===")
        writes, _ = run(store, S201, {"unocc_cool_sp": 85.0,
                                      "setpoint_status": int(SetpointStatus.UNOCCUPIED)})
        check(writes == [], "suite 201 keeps its own 85")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} ({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
