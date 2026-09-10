"""Intent storage.

The database holds what the building *should* be doing; the thermostats hold what
they are currently doing. Those are different things and the gap between them is
the reconciler's job.

This has to be the source of truth rather than the devices, for three reasons
established by testing:

* The writable points have no BACnet priority array, so there is no protocol-level
  arbitration between us and anything else writing them.
* Devices go offline (they are on Wi-Fi) and must converge when they return.
* Writes can be applied without being acknowledged, so "did that land?" is only
  answerable by comparing intent against a subsequent read.

Plain sqlite3 rather than an ORM: the schema is small, the queries are simple, and
keeping the SQL visible makes the eventual move to Postgres a contained change.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS holiday (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    rule_type     TEXT    NOT NULL CHECK (rule_type IN ('fixed','range','floating')),
    -- fixed:    month, day, and optionally year (null year = every year)
    -- range:    month/day .. end_month/end_day, optionally year
    -- floating: month, week_of_month (5 = last), day_of_week (1=Mon..7=Sun)
    year          INTEGER,
    month         INTEGER,
    day           INTEGER,
    end_month     INTEGER,
    end_day       INTEGER,
    week_of_month INTEGER,
    day_of_week   INTEGER,
    -- Schedule enum, NOT the occupancy enum: 0=Occupied, 1=Unoccupied, 3=Standby
    state         INTEGER NOT NULL DEFAULT 1,
    zone          TEXT    NOT NULL DEFAULT '*',
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    REAL    NOT NULL,
    created_by    TEXT    NOT NULL DEFAULT 'system'
);

CREATE TABLE IF NOT EXISTS setpoint_intent (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope      TEXT    NOT NULL CHECK (scope IN ('device','zone','global')),
    scope_ref  TEXT    NOT NULL,
    point_key  TEXT    NOT NULL,
    value      REAL    NOT NULL,
    updated_at REAL    NOT NULL,
    updated_by TEXT    NOT NULL DEFAULT 'system',
    UNIQUE (scope, scope_ref, point_key)
);

-- A named weekly pattern. Devices point at one of these; a handful of groups
-- ("Standard", "Extended evening", "Six-day") covers most of a building.
CREATE TABLE IF NOT EXISTS schedule_group (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    description TEXT,
    created_at  REAL    NOT NULL
);

-- One row per day per group. `transitions` is a JSON list of {"time","state"},
-- e.g. [{"time":"06:00","state":0},{"time":"18:00","state":1}]. Stored whole
-- because a day is always read and written as a unit.
CREATE TABLE IF NOT EXISTS schedule_group_day (
    group_id    INTEGER NOT NULL REFERENCES schedule_group(id) ON DELETE CASCADE,
    day_of_week INTEGER NOT NULL CHECK (day_of_week BETWEEN 1 AND 7),  -- 1=Mon
    transitions TEXT    NOT NULL,
    PRIMARY KEY (group_id, day_of_week)
);

-- Which group a device follows.
CREATE TABLE IF NOT EXISTS device_schedule (
    device_id INTEGER PRIMARY KEY,
    group_id  INTEGER NOT NULL REFERENCES schedule_group(id),
    updated_at REAL   NOT NULL,
    updated_by TEXT   NOT NULL DEFAULT 'system'
);

-- Per-device deviation from its group, for a single day. Keeping overrides at
-- day granularity means a group-wide change still reaches every day the tenant
-- has not specifically customised.
CREATE TABLE IF NOT EXISTS device_day_override (
    device_id   INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL CHECK (day_of_week BETWEEN 1 AND 7),
    transitions TEXT    NOT NULL,
    updated_at  REAL    NOT NULL,
    updated_by  TEXT    NOT NULL DEFAULT 'system',
    PRIMARY KEY (device_id, day_of_week)
);

-- Dated one-offs, created by a manager: "the office is open Sat 8 Aug 08:00-13:00".
-- Distinct from a holiday (a recurring rule) and from a bypass (immediate and
-- self-expiring). These become BACnet schedule exceptions with inline dates.
CREATE TABLE IF NOT EXISTS occupancy_exception (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    scope       TEXT    NOT NULL CHECK (scope IN ('device','zone','global')),
    scope_ref   TEXT    NOT NULL DEFAULT '*',
    start_date  TEXT    NOT NULL,              -- ISO yyyy-mm-dd
    end_date    TEXT,                          -- null = single day
    transitions TEXT    NOT NULL,              -- same JSON shape as a day
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL    NOT NULL,
    created_by  TEXT    NOT NULL DEFAULT 'system'
);

CREATE INDEX IF NOT EXISTS idx_exception_dates ON occupancy_exception (start_date, end_date);

-- Roles are fixed rather than a permission matrix: three of them cover this
-- building, and a matrix nobody audits is worse than three roles everyone
-- understands.
--   admin   -- everything, including user management
--   manager -- schedules, holidays, setpoints, exceptions, every zone
--   tenant  -- bypass only, and only in zones granted below
CREATE TABLE IF NOT EXISTS app_user (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT    NOT NULL DEFAULT '',
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL CHECK (role IN ('admin','manager','tenant')),
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    REAL    NOT NULL,
    last_login    REAL,
    -- Set when an account is created by someone else, cleared when the owner
    -- chooses their own password. Whoever creates an account necessarily sees
    -- the first password; this is what stops that being permanent.
    must_change_password INTEGER NOT NULL DEFAULT 0
);

-- Which zone a device belongs to.
--
-- The config file owns what is physically true about a device -- its BACnet id,
-- address, MAC. Zone is organisational: it changes when a tenant moves offices,
-- which is an operational act a building manager should be able to perform from
-- the UI, not a YAML edit and a service restart. So config supplies the initial
-- zone and this table overrides it from then on.
CREATE TABLE IF NOT EXISTS device_zone (
    device_id  INTEGER PRIMARY KEY,
    zone       TEXT    NOT NULL,
    updated_at REAL    NOT NULL,
    updated_by TEXT    NOT NULL DEFAULT 'system'
);

-- Which zones a tenant may act on. Managers and admins ignore this table.
CREATE TABLE IF NOT EXISTS user_zone (
    user_id INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    zone    TEXT    NOT NULL,
    PRIMARY KEY (user_id, zone)
);

-- Sessions are server-side so they can be revoked. Only a hash of the cookie
-- value is stored, so a copy of this database does not hand over live sessions.
CREATE TABLE IF NOT EXISTS session (
    token_hash TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    created_at REAL    NOT NULL,
    expires_at REAL    NOT NULL,
    user_agent TEXT
);

CREATE INDEX IF NOT EXISTS idx_session_user ON session (user_id);

-- Passkeys, for step-up verification on actions that open a door.
--
-- Registered per device, not per person: someone with a phone and a tablet
-- enrols both, and losing one revokes only that one.
--
-- sign_count is the authenticator's own counter. It must never go backwards --
-- a replayed assertion carries a stale count, which is the one cheap signal
-- that a credential has been cloned.
CREATE TABLE IF NOT EXISTS webauthn_credential (
    credential_id TEXT    PRIMARY KEY,          -- base64url, as the browser sends it
    user_id       INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    public_key    BLOB    NOT NULL,
    sign_count    INTEGER NOT NULL DEFAULT 0,
    label         TEXT    NOT NULL DEFAULT '',  -- "Herm's iPhone"
    created_at    REAL    NOT NULL,
    last_used_at  REAL
);

CREATE INDEX IF NOT EXISTS idx_webauthn_user ON webauthn_credential (user_id);

-- Challenges are single-use and short-lived. Kept server-side rather than in a
-- cookie so a replayed one cannot be resurrected by the client that saw it.
CREATE TABLE IF NOT EXISTS webauthn_challenge (
    challenge  TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    purpose    TEXT    NOT NULL CHECK (purpose IN ('register','authenticate')),
    expires_at REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    actor    TEXT NOT NULL,
    action   TEXT NOT NULL,
    target   TEXT,
    detail   TEXT,
    outcome  TEXT NOT NULL DEFAULT 'ok'
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit (ts DESC);

-- Sampled history, as opposed to the audit log's transitions.
--
-- The audit table answers "who changed something, and when". It cannot answer
-- "was 326 warm because 321 turned the cooling down", because that question
-- needs the temperature between the events, not at them. On 2026-08-05 Suite 321
-- held a +3F cooling offset for nine hours; the only readings of neighbouring
-- 326 in that whole window were its two scheduled rollovers, and two points
-- cannot show a relationship.
--
-- Wide rather than entity/attribute/value. The column set is small, fixed, and
-- entirely numeric; EAV would triple the row count and turn every comparison
-- between two suites into a self-join. Nullable throughout, because a point
-- missing from a poll must record as "not read" rather than as zero -- a zero
-- offset and an unread offset mean opposite things here.
CREATE TABLE IF NOT EXISTS reading (
    ts              REAL    NOT NULL,
    device_id       INTEGER NOT NULL,
    space_temp      REAL,
    effective_sp    REAL,
    heat_sp         REAL,
    cool_sp         REAL,
    -- SetpointStatus: 1=Occ 2=UnOcc 3=Temporary 4=StandBy. Denormalised
    -- deliberately, so a query for "when was this suite adjusted" needs only
    -- this table.
    setpoint_status INTEGER,
    heat_adjust     REAL,
    cool_adjust     REAL,
    heat_stages     REAL,
    cool_stages     REAL,
    fan_running     INTEGER,
    oa_temp         REAL,
    -- Latent load. Sensible temperature alone cannot explain a comfort
    -- complaint: on 2026-09-08, after a 63-hour unoccupied Labor Day weekend,
    -- 19 of 25 suites were within 1F of setpoint at the 06:00 rollover and
    -- eleven tenants pulled their sliders down anyway. Outdoor dewpoint had run
    -- 63-68F through the holiday and these units dehumidify only while the
    -- compressor runs, so the likely answer was moisture -- but the number that
    -- would have settled it was being polled every cycle and discarded.
    space_humidity  REAL,
    -- The Standby setpoints, recorded because the pre-cool runs in Standby and
    -- is worth exactly what they are set to. They had never been set on this
    -- building -- whatever the factory shipped was still in place as of
    -- 2026-09-08 -- and nothing could see them, so a pre-cool aimed at an 85F
    -- standby target would have run for two hours every Monday and achieved
    -- nothing at all, silently.
    standby_heat_sp REAL,
    standby_cool_sp REAL,
    -- The occupied setpoints the Standby pair is derived from. effective_sp
    -- cannot stand in for these: it carries the occupant's offset, and outside
    -- occupied hours it is the unoccupied setpoint or a point on the device's
    -- own recovery ramp. Without these two columns the question "was Standby
    -- still a degree below occupied last Monday" has no answer after the fact,
    -- which is exactly how suite 201 sat six degrees out for two days.
    occ_heat_sp     REAL,
    occ_cool_sp     REAL,
    -- No economizers are installed on this building (confirmed 2026-09-08), so
    -- this should read 0 or NULL on every unit forever. It is recorded anyway,
    -- and cheaply: the point is already in every poll, and a column that is
    -- meant to be constant is a standing assertion. If it ever reads 1, either
    -- a unit was fitted with an economizer nobody told the BMS about, or
    -- binary-output,22 does not mean here what the integration guide says.
    -- Either way that is worth finding out from the history rather than from a
    -- tenant.
    economizer_enabled INTEGER,
    PRIMARY KEY (device_id, ts)
) WITHOUT ROWID;

-- (device_id, ts) is the primary key, which serves "one suite over a window".
-- This second index serves "every suite at this moment", which is what the
-- correlation between two units actually scans.
CREATE INDEX IF NOT EXISTS idx_reading_ts ON reading (ts);
"""


@dataclass
class Holiday:
    id: int
    name: str
    rule_type: str
    state: int
    zone: str
    enabled: bool
    year: int | None = None
    month: int | None = None
    day: int | None = None
    end_month: int | None = None
    end_day: int | None = None
    week_of_month: int | None = None
    day_of_week: int | None = None
    # 'global' | 'zone' | 'device'. Matches occupancy_exception, so both kinds of
    # scheduling override are scoped with one vocabulary.
    scope: str = "global"
    scope_ref: str = "*"

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items()}


class Store:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL so the reconciler reading does not block the API writing.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Bring an existing database up to the current shape.

        `CREATE TABLE IF NOT EXISTS` silently leaves older tables alone, so
        columns added after a database exists have to be applied explicitly.
        """
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(holiday)")}

        # Holidays originally carried a bare `zone`. Exceptions already used
        # scope/scope_ref, which also expresses "this one device" -- worth having
        # both work the same way rather than two vocabularies for one idea.
        if "scope" not in columns:
            self._conn.execute(
                "ALTER TABLE holiday ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'"
            )
            self._conn.execute(
                "ALTER TABLE holiday ADD COLUMN scope_ref TEXT NOT NULL DEFAULT '*'"
            )
            # Carry existing rows across: anything that named a zone becomes
            # zone-scoped, and '*' stays global.
            self._conn.execute(
                "UPDATE holiday SET scope = 'zone', scope_ref = zone"
                " WHERE zone IS NOT NULL AND zone != '*'"
            )
            self.log("migration", "holiday.scope_columns_added")

        reading_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(reading)")}
        # Both points were already in every poll; only the recording is new. Left
        # NULL for history rather than backfilled, because "not read" and "read as
        # zero" mean opposite things in this table and there is no honest value to
        # put in the rows that predate the column.
        if "space_humidity" not in reading_columns:
            self._conn.execute("ALTER TABLE reading ADD COLUMN space_humidity REAL")
            self.log("migration", "reading.space_humidity_added")
        if "economizer_enabled" not in reading_columns:
            self._conn.execute("ALTER TABLE reading ADD COLUMN economizer_enabled INTEGER")
            self.log("migration", "reading.economizer_enabled_added")
        for column in ("standby_heat_sp", "standby_cool_sp",
                       "occ_heat_sp", "occ_cool_sp"):
            if column not in reading_columns:
                self._conn.execute(f"ALTER TABLE reading ADD COLUMN {column} REAL")
                self.log("migration", f"reading.{column}_added")

        user_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(app_user)")}
        if "must_change_password" not in user_columns:
            self._conn.execute(
                "ALTER TABLE app_user ADD COLUMN must_change_password"
                " INTEGER NOT NULL DEFAULT 0"
            )
            # Existing accounts are left alone deliberately. Forcing a reset on
            # everyone at once would lock the building's managers out of a system
            # they are mid-way through commissioning, to fix a risk that only
            # applies to passwords someone else chose.
            self.log("migration", "app_user.must_change_password_added")

    def close(self) -> None:
        self._conn.close()

    # --- audit ------------------------------------------------------------------

    def log(
        self,
        actor: str,
        action: str,
        target: str | None = None,
        detail: Any = None,
        outcome: str = "ok",
    ) -> None:
        self._conn.execute(
            "INSERT INTO audit (ts, actor, action, target, detail, outcome)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                actor,
                action,
                target,
                json.dumps(detail) if detail is not None else None,
                outcome,
            ),
        )
        self._conn.commit()

    def recent_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d["detail"]) if d["detail"] else None
            out.append(d)
        return out

    # --- sampled history --------------------------------------------------------
    #
    # Written by the poller on its own interval, which is deliberately slower than
    # the poll interval: 30 s polling exists so a dead unit is noticed quickly,
    # not because a room's temperature changes meaningfully in half a minute. A
    # suite takes tens of minutes to respond to a setpoint change, so five-minute
    # samples describe the thermal behaviour just as well at a twelfth the rows.

    READING_COLUMNS = (
        "space_temp", "effective_sp", "heat_sp", "cool_sp", "setpoint_status",
        "heat_adjust", "cool_adjust", "heat_stages", "cool_stages", "fan_running",
        "oa_temp", "space_humidity", "economizer_enabled",
        "standby_heat_sp", "standby_cool_sp", "occ_heat_sp", "occ_cool_sp",
    )

    # Point key -> column, for the ones whose names differ. The rest match.
    READING_FROM_POINT = {
        "heat_sp": "effective_heat_sp",
        "cool_sp": "effective_cool_sp",
        "heat_stages": "active_heat_stages",
        "cool_stages": "active_cool_stages",
    }

    @classmethod
    def reading_row(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Pick the recorded columns out of a poll's values.

        Anything absent stays None rather than becoming 0. A thermostat that did
        not return its cooling offset has not told us the offset is zero, and a
        history that cannot tell those apart is worse than no history.
        """
        row: dict[str, Any] = {}
        for column in cls.READING_COLUMNS:
            value = values.get(cls.READING_FROM_POINT.get(column, column))
            if isinstance(value, bool):
                value = int(value)
            row[column] = value if isinstance(value, (int, float)) else None
        return row

    def record_readings(self, ts: float, rows: Iterable[tuple[int, dict[str, Any]]]) -> int:
        """Write one sample per device, in a single transaction.

        Every device in a sample shares one timestamp, taken by the caller. Using
        each row's own arrival time would scatter a cycle across several seconds
        and make "every suite at this moment" a range query over a moving target.

        `INSERT OR REPLACE` because the primary key is (device_id, ts): a retry or
        an overlapping cycle rewrites the sample rather than raising.
        """
        columns = ("ts", "device_id", *self.READING_COLUMNS)
        payload = [
            (ts, device_id, *(self.reading_row(values)[c] for c in self.READING_COLUMNS))
            for device_id, values in rows
        ]
        if not payload:
            return 0
        self._conn.executemany(
            f"INSERT OR REPLACE INTO reading ({', '.join(columns)})"
            f" VALUES ({', '.join('?' for _ in columns)})",
            payload,
        )
        self._conn.commit()
        return len(payload)

    def readings(self, device_id: int | None = None, since: float | None = None,
                 until: float | None = None, limit: int = 20000) -> list[dict[str, Any]]:
        """Samples in ascending time order, oldest first.

        Ascending because every consumer of this -- a chart, a correlation, a
        CSV -- wants time running forwards, unlike the audit log where the
        interesting row is the most recent one.
        """
        where, params = [], []
        if device_id is not None:
            where.append("device_id = ?")
            params.append(device_id)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if until is not None:
            where.append("ts <= ?")
            params.append(until)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM reading{clause} ORDER BY ts LIMIT ?", params
        ).fetchall()
        return [dict(r) for r in rows]

    def reading_span(self) -> dict[str, Any]:
        """What the history actually covers, for /health and the UI."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS samples, MIN(ts) AS oldest, MAX(ts) AS newest,"
            " COUNT(DISTINCT device_id) AS devices FROM reading"
        ).fetchone()
        return dict(row) if row else {}

    def prune_readings(self, retention_days: float) -> int:
        """Drop samples older than the retention window.

        Unbounded growth is the failure mode of every history table. At 16 devices
        and five-minute samples this is roughly 4,600 rows a day, so ninety days
        is about 415,000 rows -- tens of megabytes, on a database that currently
        holds a few hundred kilobytes of intent.
        """
        if retention_days <= 0:
            return 0
        cutoff = time.time() - retention_days * 86400
        cur = self._conn.execute("DELETE FROM reading WHERE ts < ?", (cutoff,))
        self._conn.commit()
        return cur.rowcount or 0

    # --- holidays ---------------------------------------------------------------

    def add_holiday(self, actor: str = "system", **fields: Any) -> int:
        cols = (
            "name", "rule_type", "year", "month", "day", "end_month", "end_day",
            "week_of_month", "day_of_week", "state", "zone", "enabled",
            "scope", "scope_ref",
        )
        values = {c: fields.get(c) for c in cols}
        values["state"] = fields.get("state", 1)
        values["enabled"] = int(fields.get("enabled", True))
        values["scope"] = fields.get("scope", "global")
        values["scope_ref"] = fields.get("scope_ref", "*")
        # The legacy `zone` column is kept in step with scope so the two can never
        # disagree while anything still reads it.
        values["zone"] = values["scope_ref"] if values["scope"] == "zone" else "*"

        cur = self._conn.execute(
            f"INSERT INTO holiday ({', '.join(cols)}, created_at, created_by)"
            f" VALUES ({', '.join('?' for _ in cols)}, ?, ?)",
            (*[values[c] for c in cols], time.time(), actor),
        )
        self._conn.commit()
        holiday_id = int(cur.lastrowid)
        self.log(actor, "holiday.add", str(holiday_id), values)
        return holiday_id

    def delete_holiday(self, holiday_id: int, actor: str = "system") -> bool:
        cur = self._conn.execute("DELETE FROM holiday WHERE id = ?", (holiday_id,))
        self._conn.commit()
        if cur.rowcount:
            self.log(actor, "holiday.delete", str(holiday_id))
        return bool(cur.rowcount)

    def holidays(
        self,
        device_id: int | None = None,
        zone: str | None = None,
        enabled_only: bool = True,
    ) -> list[Holiday]:
        """Holiday rules, optionally narrowed to those applying to one device.

        Pass both `device_id` and its resolved `zone` to get everything that
        applies to it: global rules, rules for its zone, and rules naming it
        specifically.
        """
        sql = "SELECT * FROM holiday"
        clauses, params = [], []
        if enabled_only:
            clauses.append("enabled = 1")
        if device_id is not None or zone is not None:
            scoped = ["scope = 'global'"]
            if zone is not None:
                scoped.append("(scope = 'zone' AND scope_ref = ?)")
                params.append(zone)
            if device_id is not None:
                scoped.append("(scope = 'device' AND scope_ref = ?)")
                params.append(str(device_id))
            clauses.append("(" + " OR ".join(scoped) + ")")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY month, day, id"

        return [
            Holiday(
                id=r["id"], name=r["name"], rule_type=r["rule_type"], state=r["state"],
                zone=r["zone"], enabled=bool(r["enabled"]), year=r["year"],
                month=r["month"], day=r["day"], end_month=r["end_month"],
                end_day=r["end_day"], week_of_month=r["week_of_month"],
                day_of_week=r["day_of_week"],
                scope=r["scope"], scope_ref=r["scope_ref"],
            )
            for r in self._conn.execute(sql, params).fetchall()
        ]

    # --- device zone ------------------------------------------------------------

    def device_zone(self, device_id: int) -> str | None:
        """The DB override, or None to fall back to the configured zone."""
        r = self._conn.execute(
            "SELECT zone FROM device_zone WHERE device_id = ?", (device_id,)
        ).fetchone()
        return r["zone"] if r else None

    def device_zones(self) -> dict[int, str]:
        return {
            r["device_id"]: r["zone"]
            for r in self._conn.execute("SELECT device_id, zone FROM device_zone")
        }

    def set_device_zone(self, device_id: int, zone: str, actor: str = "system") -> None:
        self._conn.execute(
            "INSERT INTO device_zone (device_id, zone, updated_at, updated_by)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (device_id) DO UPDATE SET zone = excluded.zone,"
            " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (device_id, zone, time.time(), actor),
        )
        self._conn.commit()
        self.log(actor, "device.set_zone", str(device_id), {"zone": zone})

    # --- setpoint intent --------------------------------------------------------

    def set_setpoint(
        self, scope: str, scope_ref: str, point_key: str, value: float, actor: str = "system"
    ) -> None:
        self._conn.execute(
            "INSERT INTO setpoint_intent (scope, scope_ref, point_key, value, updated_at,"
            " updated_by) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (scope, scope_ref, point_key) DO UPDATE SET"
            " value = excluded.value, updated_at = excluded.updated_at,"
            " updated_by = excluded.updated_by",
            (scope, scope_ref, point_key, value, time.time(), actor),
        )
        self._conn.commit()
        self.log(actor, "setpoint.set", f"{scope}:{scope_ref}", {point_key: value})

    def setpoints_for(self, device_id: int, zone: str) -> dict[str, float]:
        """Resolve intent for one device, most specific scope winning."""
        resolved: dict[str, float] = {}
        for scope, ref in (("global", "*"), ("zone", zone), ("device", str(device_id))):
            for r in self._conn.execute(
                "SELECT point_key, value FROM setpoint_intent WHERE scope = ? AND scope_ref = ?",
                (scope, ref),
            ):
                resolved[r["point_key"]] = r["value"]
        return resolved

    # --- schedule groups --------------------------------------------------------

    def add_group(
        self, name: str, week: dict[int, list[dict]], description: str = "", actor: str = "system"
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO schedule_group (name, description, created_at) VALUES (?, ?, ?)",
            (name, description, time.time()),
        )
        group_id = int(cur.lastrowid)
        for day, transitions in week.items():
            self._conn.execute(
                "INSERT INTO schedule_group_day (group_id, day_of_week, transitions)"
                " VALUES (?, ?, ?)",
                (group_id, day, json.dumps(transitions)),
            )
        self._conn.commit()
        self.log(actor, "group.add", name, {"id": group_id, "days": len(week)})
        return group_id

    def set_group_day(
        self, group_id: int, day_of_week: int, transitions: list[dict], actor: str = "system"
    ) -> None:
        self._conn.execute(
            "INSERT INTO schedule_group_day (group_id, day_of_week, transitions)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT (group_id, day_of_week) DO UPDATE SET transitions = excluded.transitions",
            (group_id, day_of_week, json.dumps(transitions)),
        )
        self._conn.commit()
        self.log(actor, "group.set_day", str(group_id), {"day": day_of_week, "t": transitions})

    def groups(self) -> list[dict[str, Any]]:
        out = []
        for g in self._conn.execute("SELECT * FROM schedule_group ORDER BY name"):
            days = {
                r["day_of_week"]: json.loads(r["transitions"])
                for r in self._conn.execute(
                    "SELECT day_of_week, transitions FROM schedule_group_day WHERE group_id = ?",
                    (g["id"],),
                )
            }
            out.append({"id": g["id"], "name": g["name"], "description": g["description"],
                        "week": days})
        return out

    def group_week(self, group_id: int) -> dict[int, list[dict]]:
        return {
            r["day_of_week"]: json.loads(r["transitions"])
            for r in self._conn.execute(
                "SELECT day_of_week, transitions FROM schedule_group_day WHERE group_id = ?",
                (group_id,),
            )
        }

    def assign_group(self, device_id: int, group_id: int, actor: str = "system") -> None:
        self._conn.execute(
            "INSERT INTO device_schedule (device_id, group_id, updated_at, updated_by)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (device_id) DO UPDATE SET group_id = excluded.group_id,"
            " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (device_id, group_id, time.time(), actor),
        )
        self._conn.commit()
        self.log(actor, "device.assign_group", str(device_id), {"group_id": group_id})

    def group_for_device(self, device_id: int) -> int | None:
        r = self._conn.execute(
            "SELECT group_id FROM device_schedule WHERE device_id = ?", (device_id,)
        ).fetchone()
        return int(r["group_id"]) if r else None

    # --- per-device day overrides ----------------------------------------------

    def set_day_override(
        self, device_id: int, day_of_week: int, transitions: list[dict], actor: str = "system"
    ) -> None:
        self._conn.execute(
            "INSERT INTO device_day_override (device_id, day_of_week, transitions,"
            " updated_at, updated_by) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (device_id, day_of_week) DO UPDATE SET"
            " transitions = excluded.transitions, updated_at = excluded.updated_at,"
            " updated_by = excluded.updated_by",
            (device_id, day_of_week, json.dumps(transitions), time.time(), actor),
        )
        self._conn.commit()
        self.log(actor, "device.day_override", str(device_id),
                 {"day": day_of_week, "transitions": transitions})

    def clear_day_override(self, device_id: int, day_of_week: int, actor: str = "system") -> bool:
        cur = self._conn.execute(
            "DELETE FROM device_day_override WHERE device_id = ? AND day_of_week = ?",
            (device_id, day_of_week),
        )
        self._conn.commit()
        if cur.rowcount:
            self.log(actor, "device.clear_override", str(device_id), {"day": day_of_week})
        return bool(cur.rowcount)

    def day_overrides(self, device_id: int) -> dict[int, list[dict]]:
        return {
            r["day_of_week"]: json.loads(r["transitions"])
            for r in self._conn.execute(
                "SELECT day_of_week, transitions FROM device_day_override WHERE device_id = ?",
                (device_id,),
            )
        }

    # --- dated one-off exceptions ----------------------------------------------

    def add_exception(
        self,
        name: str,
        start_date: str,
        transitions: list[dict],
        end_date: str | None = None,
        scope: str = "global",
        scope_ref: str = "*",
        actor: str = "system",
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO occupancy_exception (name, scope, scope_ref, start_date, end_date,"
            " transitions, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, scope, scope_ref, start_date, end_date, json.dumps(transitions),
             time.time(), actor),
        )
        self._conn.commit()
        exception_id = int(cur.lastrowid)
        self.log(actor, "exception.add", name,
                 {"id": exception_id, "start": start_date, "end": end_date})
        return exception_id

    def delete_exception(self, exception_id: int, actor: str = "system") -> bool:
        cur = self._conn.execute("DELETE FROM occupancy_exception WHERE id = ?", (exception_id,))
        self._conn.commit()
        if cur.rowcount:
            self.log(actor, "exception.delete", str(exception_id))
        return bool(cur.rowcount)

    def all_exceptions(self, upcoming_only: bool = False) -> list[dict[str, Any]]:
        """Every exception regardless of scope, for the management view."""
        sql = "SELECT * FROM occupancy_exception"
        params: list[Any] = []
        if upcoming_only:
            sql += " WHERE COALESCE(end_date, start_date) >= ?"
            params.append(dt.date.today().isoformat())
        sql += " ORDER BY start_date"
        return [
            {**dict(r), "transitions": json.loads(r["transitions"])}
            for r in self._conn.execute(sql, params).fetchall()
        ]

    def exceptions_for(
        self, device_id: int, zone: str, on_or_after: str | None = None
    ) -> list[dict[str, Any]]:
        """Exceptions applying to a device, optionally only current/future ones.

        Past exceptions are filtered out rather than deleted, so the audit trail
        keeps them, but they stop consuming space in the device's exception list.
        """
        sql = (
            "SELECT * FROM occupancy_exception WHERE enabled = 1 AND ("
            " (scope = 'global') OR (scope = 'zone' AND scope_ref = ?)"
            " OR (scope = 'device' AND scope_ref = ?))"
        )
        params: list[Any] = [zone, str(device_id)]
        if on_or_after:
            sql += " AND COALESCE(end_date, start_date) >= ?"
            params.append(on_or_after)
        sql += " ORDER BY start_date"

        return [
            {**dict(r), "transitions": json.loads(r["transitions"])}
            for r in self._conn.execute(sql, params).fetchall()
        ]
