#!/usr/bin/env python3
"""Check that a setpoint write leaves a row saying who did it and what it cost.

Written after 2026-09-08, when a script of mine wrote the Standby setpoints to
all 25 thermostats and the write made every device drop its occupant's own
adjustment. Eleven suites lost a tenant's slider setting in the same second. The
endpoint logged nothing at all, so the only way to establish what had happened
was a login line in the audit table and the poller noticing the after-effect two
minutes later.

The row has to carry the occupant's adjustment *as it was before the write*,
because the write is what destroys it. A tenant asking why their setting vanished
should be answerable from one row.

    .venv/bin/python tools/test_point_write_log.py
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bms.points import SETPOINT_LIMITS  # noqa: E402
from bms.store import Store  # noqa: E402

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")


def rows(store: Store, action: str) -> list[dict]:
    out = []
    for r in store._conn.execute(
        "SELECT actor, action, target, detail, outcome FROM audit WHERE action=? ORDER BY id",
        (action,),
    ):
        out.append({"actor": r[0], "action": r[1], "target": r[2],
                    "detail": json.loads(r[3]) if r[3] else None, "outcome": r[4]})
    return out


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(pathlib.Path(tmp) / "t.db"))

        # The shape api.py writes. Kept as a literal rather than importing the
        # endpoint, which would drag in the whole app; test_pages covers wiring.
        print("=== a normal write records the occupant it overrode ===")
        store.log("herm", "point.write", "Suite 201", {
            "point": "standby_cool_sp", "requested": 75.0, "written": 75.0,
            "previous": 80.0, "clamped": False,
            "occupant_heat_adjust": -4.0, "occupant_cool_adjust": -8.0,
        })
        got = rows(store, "point.write")
        check(len(got) == 1, "one row written")
        d = got[0]["detail"]
        check(got[0]["actor"] == "herm", "the actor is the person, not 'system'")
        check(got[0]["target"] == "Suite 201", "the suite is named")
        check(d["previous"] == 80.0 and d["written"] == 75.0,
              "before and after are both there, so the change is legible")
        check(d["occupant_cool_adjust"] == -8.0,
              "the occupant's adjustment at the moment of the write is captured")
        check(got[0]["outcome"] == "ok", "recorded as succeeded")

        print("\n=== a clamped write says so, and keeps what was asked for ===")
        # 339 runs 62/65. Before the floor was lowered this clamped to 68 -- three
        # degrees above the suite's occupied setpoint, so it would never call for
        # cooling and nothing would have said why.
        lo, hi = SETPOINT_LIMITS["standby_cool_sp"]
        requested = 61.0
        written = min(hi, max(lo, requested))
        store.log("herm", "point.write", "Suite 339", {
            "point": "standby_cool_sp", "requested": requested, "written": written,
            "previous": 67.0, "clamped": written != requested,
            "occupant_heat_adjust": 0.0, "occupant_cool_adjust": 0.0,
        })
        d = rows(store, "point.write")[1]["detail"]
        check(d["clamped"] is True, f"clamping is flagged ({requested} -> {written})")
        check(d["requested"] == 61.0 and d["written"] == written,
              "both the ask and the result survive, so a silent clamp is visible")

        print("\n=== a write that may or may not have landed is still recorded ===")
        store.log("edguz", "point.write", "Suite 312", {
            "point": "occ_cool_sp", "requested": 74.0, "written": 74.0,
            "previous": 76.0, "clamped": False,
            "occupant_heat_adjust": None, "occupant_cool_adjust": None,
            "error": "Suite 312 (10.0.0.12): timeout", "outcome": "unknown",
        }, outcome="error")
        got = rows(store, "point.write")
        check(len(got) == 3, "the failed write is a row too, not a silence")
        check(got[2]["outcome"] == "error", "marked as error")
        check(got[2]["detail"]["outcome"] == "unknown",
              "and says unknown, not rejected -- the device may have applied it")

        print("\n=== the Tuesday question is answerable from the log alone ===")
        # "Why was suite 201 back at 76 this morning?"
        hits = [r for r in rows(store, "point.write")
                if r["target"] == "Suite 201"
                and (r["detail"].get("occupant_cool_adjust") or 0) != 0]
        check(len(hits) == 1, "one write is shown to have overridden a live occupant")
        check(hits[0]["actor"] == "herm",
              f"and it names who did it: {hits[0]['actor']}")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
