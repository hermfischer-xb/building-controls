"""Routes for the operator interface.

These render pages only. Every mutation the pages perform goes back through the
JSON API from the browser, so role checks are not duplicated here -- if the API
would refuse it, the button fails and says so.

Pages redirect an unauthenticated visitor to the login form rather than returning
401, because a person typing a URL deserves a way in, not a status code.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..auth import COOKIE_NAME
from ..schedules import DAYS
from . import pages


# Sentinel: distinguishes "the middleware cached None" from "nothing cached".
_MISSING = object()


def build_router(
    cfg,
    cache,
    store,
    auth,
    reconciler,
    client,
    zones,
    passkeys,
    require_device: Callable[[int, Any], Any],
    access_buttons: Callable[[Any], Any],
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def visitor(request: Request):
        # The force-password-change middleware already resolved this session for
        # page GETs and left it on request.state. Reusing it avoids a second
        # identical lookup on every page load. `_MISSING` rather than None as the
        # default, because None is a real answer here -- "resolved, nobody signed
        # in" must not fall through to resolving again.
        cached = getattr(request.state, "session_user", _MISSING)
        if cached is not _MISSING:
            return cached
        token = request.cookies.get(COOKIE_NAME)
        return auth.resolve_session(token) if token else None

    def signin(request: Request) -> RedirectResponse:
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    def visible_devices(user) -> list[dict]:
        # Sorted here rather than left in cache order, which is the order the
        # devices happen to appear in devices.yaml. That file is where the
        # building's wiring is recorded; someone appending a new thermostat
        # should not have to think about where it lands on a screen, and someone
        # wanting the screen reordered should not have to edit it.
        #
        # Zone first, then device id: floor 2 above floor 3, and 205 before 231
        # numerically. Sorting on the name would work only while every suite is
        # a three-digit number -- "Suite 1002" would file between 100 and 101.
        stale_after = cfg.poll_interval_seconds * 3
        return [
            d.to_dict(stale_after)
            for d in sorted(cache.all(), key=lambda d: (d.zone, d.device_id))
            if user.may_access_zone(d.zone)
        ]

    @router.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        # A tenant with a single suite should land on it, not on a table with one
        # row. `controls.example.com` is the link they are given, and the
        # dashboard is an operator's screen -- the tenant page is the one built
        # for a phone, and it carries the same doors and lights.
        if user.role == "tenant":
            mine = visible_devices(user)
            if len(mine) == 1:
                return RedirectResponse(f"/t/{mine[0]['device_id']}", status_code=303)

        status = reconciler.status if user.at_least("manager") else None
        # Doors and lights belong on the page people actually land on. Reaching
        # them only from /t/{device} meant anyone who signed in without a
        # bookmarked deep link had no way to open a door at all.
        access = await access_buttons(user)
        return HTMLResponse(
            pages.dashboard(user, visible_devices(user), status, reconciler.outdoor,
                            doors=access["doors"], lighting=access["lighting"])
        )

    @router.get("/ui/devices/{device_id}", response_class=HTMLResponse)
    async def device(request: Request, device_id: int):
        user = visitor(request)
        if user is None:
            return signin(request)

        device_cfg = require_device(device_id, user)
        state = cache.get(device_id)
        if state is None:
            raise HTTPException(404, f"no device {device_id}")

        group_id = store.group_for_device(device_id)
        groups = store.groups() if user.at_least("manager") else []
        overrides = store.day_overrides(device_id)

        # Read the live schedule off the device. It is the honest source -- what the
        # thermostat holds may differ from intent until a reconcile runs.
        weekly = None
        try:
            raw = await client.read_weekly_schedule(device_cfg, "schedule,2")
            weekly = {
                DAYS[i]: [
                    {"time": f"{tv.time[0]:02d}:{tv.time[1]:02d}",
                     "state": int(tv.value.get_value())}
                    for tv in (entry.daySchedule or [])
                ]
                for i, entry in enumerate(raw)
            }
        except Exception:  # noqa: BLE001 - an offline device must still render
            weekly = None

        return HTMLResponse(
            pages.device_detail(
                user, state.to_dict(cfg.poll_interval_seconds * 3),
                groups, group_id, overrides, weekly,
                known_zones=zones.known() if user.at_least("manager") else None,
                outdoor=reconciler.outdoor,
            )
        )

    @router.get("/ui/password", response_class=HTMLResponse)
    async def password_page(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        return HTMLResponse(pages.password_page(user))

    @router.get("/ui/security", response_class=HTMLResponse)
    async def security(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        creds = [
            {"credential_id": c.credential_id, "label": c.label,
             "created_at": c.created_at, "last_used_at": c.last_used_at}
            for c in (passkeys.credentials_for(user.id) if passkeys.configured else [])
        ]
        return HTMLResponse(pages.security_page(user, creds, passkeys.configured))

    @router.get("/ui/zones", response_class=HTMLResponse)
    async def zones_page(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        if not user.at_least("manager"):
            return RedirectResponse("/", status_code=303)

        mapping = [
            {"device_id": d.device_id, "name": d.name, "address": d.address,
             "zone": zones.of(d)}
            for d in cfg.devices
        ]
        tenants = [u for u in auth.users() if u["role"] == "tenant" and u["active"]]
        return HTMLResponse(pages.zones_page(user, mapping, zones.known(), tenants))

    @router.get("/ui/schedules", response_class=HTMLResponse)
    async def schedules(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        if not user.at_least("manager"):
            return RedirectResponse("/", status_code=303)

        assignments = [
            {"name": d.name, "group_id": store.group_for_device(d.device_id)}
            for d in cfg.devices
        ]
        members: dict[str, list[str]] = {}
        # Which group(s) each zone's devices are on, so the zone picker can say
        # what a zone is already set to. Without this the control could not show
        # its own effect: after assigning, the group select fell back to the
        # alphabetically first group and read as though nothing had happened.
        zone_groups: dict[str, set] = {}
        for d in cfg.devices:
            zone = zones.of(d)
            members.setdefault(zone, []).append(d.name)
            zone_groups.setdefault(zone, set()).add(store.group_for_device(d.device_id))
        return HTMLResponse(pages.schedules(
            user, store.groups(), assignments,
            known_zones=[z for z in zones.known() if members.get(z)],
            zone_members=members,
            zone_groups={z: sorted(g, key=lambda v: (v is None, v))
                         for z, g in zone_groups.items()},
        ))

    @router.get("/ui/holidays", response_class=HTMLResponse)
    async def holidays(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        if not user.at_least("manager"):
            return RedirectResponse("/", status_code=303)

        from ..holidays import occurrences

        year = dt.date.today().year
        rules = [
            {**h.to_dict(), "dates": [str(d) for d in occurrences(h, year)]}
            for h in store.holidays(enabled_only=False)
        ]
        return HTMLResponse(
            pages.holidays(
                user, rules, store.all_exceptions(upcoming_only=True), year,
                known_zones=zones.known(),
                devices=[{"device_id": d.device_id, "name": d.name} for d in cfg.devices],
            )
        )

    @router.get("/ui/system", response_class=HTMLResponse)
    async def system(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        if not user.at_least("manager"):
            return RedirectResponse("/", status_code=303)

        devices = cache.all()
        online = sum(1 for d in devices if d.online)
        health = {
            "devices_total": len(devices),
            "devices_online": online,
            "poll_interval_seconds": cfg.poll_interval_seconds,
        }
        return HTMLResponse(
            pages.system(user, health, reconciler.status, store.recent_audit(40),
                         links=[d.to_dict(cfg.poll_interval_seconds * 3) for d in devices])
        )

    @router.get("/ui/users", response_class=HTMLResponse)
    async def users(request: Request):
        user = visitor(request)
        if user is None:
            return signin(request)
        if not user.at_least("admin"):
            return RedirectResponse("/", status_code=303)

        return HTMLResponse(pages.users(user, auth.users(), zones.known()))

    return router
