#!/usr/bin/env python3
"""Check the pre-cool lands on the mornings that follow a closed building.

Written against the case that prompted it: the Tuesday after Labor Day 2026,
when the suites came back within a degree of setpoint and eleven tenants still
reached for the slider. The weekly pattern cannot express that morning -- Monday
is normally open -- so it has to arrive as a dated exception.

    .venv/bin/python tools/test_precool.py
"""

from __future__ import annotations

import datetime as dt
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bms.holidays import occurrences  # noqa: E402
from bms.points import ScheduleState  # noqa: E402
from bms.schedules import (  # noqa: E402
    CLOSED_DAY,
    DEFAULT_GROUPS,
    precool_exceptions,
    precool_week,
    with_precool,
)
from bms.store import Holiday  # noqa: E402

OCC, UNOCC, STANDBY = (int(ScheduleState.OCCUPIED), int(ScheduleState.UNOCCUPIED),
                       int(ScheduleState.STANDBY))
OPEN = [{"time": "06:00", "state": OCC}, {"time": "18:00", "state": UNOCC}]
STANDARD = {**{d: OPEN for d in range(1, 6)}, 6: CLOSED_DAY, 7: CLOSED_DAY}

results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")


def times(day: list[dict]) -> list[tuple[str, int]]:
    return [(t["time"], t["state"]) for t in day]


def main() -> int:
    print("=== the weekly pattern pre-cools Monday and nothing else ===")
    week = precool_week(STANDARD)
    check(times(week[1]) == [("04:00", STANDBY), ("06:00", OCC), ("18:00", UNOCC)],
          "Monday gains a 04:00 Standby ahead of its 06:00 occupancy")
    for day in (2, 3, 4, 5):
        check(times(week[day]) == times(OPEN),
              f"day {day} follows an open day and is untouched")
    check(week[6] == CLOSED_DAY and week[7] == CLOSED_DAY, "the weekend stays shut")

    print("\n=== Standby, not an earlier Occupied ===")
    # The distinction is the reason this exists: Occupied means continuous fan,
    # which re-evaporates the condensate the pre-cool just removed.
    check(all(t["state"] != OCC for t in week[1] if t["time"] < "06:00"),
          "nothing before 06:00 is Occupied")
    check(sum(1 for t in week[1] if t["state"] == OCC) == 1,
          "the day still has exactly one occupied transition")

    print("\n=== a seven-day building has no soak, so gets no pre-cool ===")
    seven = {d: OPEN for d in range(1, 8)}
    check(precool_week(seven) == {d: list(OPEN) for d in range(1, 8)},
          "every day open: unchanged")

    print("\n=== a day that opens too early to fit one is declined, not clamped ===")
    early = [{"time": "01:00", "state": OCC}, {"time": "18:00", "state": UNOCC}]
    check(with_precool(early) == early, "01:00 opening: left alone")
    check(times(with_precool([{"time": "02:00", "state": OCC}])) ==
          [("00:00", STANDBY), ("02:00", OCC)], "02:00 opening: fits exactly")

    print("\n=== an entry already in the slot is somebody's intent ===")
    taken = [{"time": "04:00", "state": UNOCC}, {"time": "06:00", "state": OCC}]
    check(with_precool(taken) == taken, "existing 04:00 entry is not overwritten")

    print("\n=== the Tuesday after Labor Day 2026 ===")
    labor = Holiday(id=7, name="Labor Day", rule_type="floating", state=1, zone="*",
                    enabled=True, month=9, week_of_month=1, day_of_week=1)
    dates = set(occurrences(labor, 2026))
    check(dt.date(2026, 9, 7) in dates, "Labor Day 2026 resolves to Mon 07 Sep")

    exceptions = precool_exceptions(STANDARD, dates, dt.date(2026, 9, 1), days=30)
    got = {e["start_date"] for e in exceptions}
    check(got == {"2026-09-08"},
          f"exactly one dated pre-cool, on the Tuesday: {sorted(got)}")
    check(times(exceptions[0]["transitions"]) ==
          [("04:00", STANDBY), ("06:00", OCC), ("18:00", UNOCC)],
          "and it carries the whole day, not just the Standby")

    print("\n=== Mondays are not restated as exceptions ===")
    # They are already in the weeklySchedule; spending a device exception slot on
    # them would crowd out the holidays that genuinely need one.
    plain = precool_exceptions(STANDARD, set(), dt.date(2026, 9, 1), days=60)
    check(plain == [], "no holidays, no exceptions -- the week already covers Monday")

    print("\n=== a midweek holiday earns one too ===")
    july4 = Holiday(id=6, name="Independence Day", rule_type="fixed", state=1,
                    zone="*", enabled=True, month=7, day=4)
    d2029 = set(occurrences(july4, 2029))       # Wed 04 Jul 2029
    check(dt.date(2029, 7, 4).isoweekday() == 3, "4 Jul 2029 is a Wednesday")
    got = {e["start_date"] for e in
           precool_exceptions(STANDARD, d2029, dt.date(2029, 7, 1), days=14)}
    check(got == {"2029-07-05"}, f"the Thursday after gets it: {sorted(got)}")

    print("\n=== a holiday landing on a Monday does not double up ===")
    got = {e["start_date"] for e in
           precool_exceptions(STANDARD, dates, dt.date(2026, 9, 1), days=30)}
    check("2026-09-07" not in got, "the holiday itself is never a pre-cool day")

    print("\n=== the shipped groups all survive it ===")
    for group in DEFAULT_GROUPS:
        out = precool_week(group["week"])
        check(all(len(v) <= 8 for v in out.values()),
              f"{group['name']}: still within the device's 8-transition limit")

    failures = results.count(False)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
