"""HTTP surface over the cache.

Reads are served from the poll cache and never touch the wire, so the API stays
fast and a slow or offline thermostat cannot stall a page load. Writes go straight
through, because a write the user cannot see land is worse than a slow one.

There is deliberately no authentication here yet -- this is the gateway, bound to
loopback. Auth, roles and the tenant request workflow belong in the application
layer in front of it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
)
from pydantic import BaseModel, Field

from .auth import (
    COOKIE_NAME, SESSION_TTL_SECONDS, AuthStore, LoginThrottle, User,
    generate_password,
)
from .bacnet import BACNET_FAULTS, BacnetClient, DeviceUnreachable
from .cache import Cache
from .config import Config
from .holidays import US_FEDERAL_DEFAULTS, describe, occurrences
from .passkeys import VERIFICATION_WINDOW_SECONDS, PasskeyError, Passkeys
from .points import BY_KEY, POINTS, SETPOINT_LIMITS, OccupancyState
from .poller import Poller
from .schedules import (
    CLOSED_DAY,
    DAYS,
    DEFAULT_GROUPS,
    resolve_week,
    validate_transitions,
    week_summary,
)
from .reconciler import Reconciler
from .store import Store
from .truportal import TruPortal, TruPortalError
from .zones import Zones
from .tenant_page import render as render_tenant
from .tenant_page import render_login
from .ui.routes import build_router as build_ui_router

log = logging.getLogger(__name__)

# How long a page render may spend waiting on the access panel before drawing the
# buttons without its labels. Nothing a person is standing at a door for should
# wait on a device that is not answering.
ACCESS_UI_BUDGET = 3.0

# A lighting action at or above this needs a deliberate press rather than a tap,
# the same as a door. Ten minutes of corridor light fired by accident costs
# nothing and switches itself off; the six-hour maintenance action lights the
# whole building until the evening, which is real money and someone noticing.
# Thirty minutes is the line between the two, with nothing configured near it.
#
# A press in the few minutes before a lighting schedule opens is answered with a
# steady on rather than a pulse (see _lighting_plan), so it burns until that
# evening instead of ten minutes. It stays cheap anyway: the schedule was about
# to light the same relay, so the accident costs the minutes in between.
LONG_LIGHTING_SECONDS = 30 * 60


class LightingPlan(NamedTuple):
    """What firing a lighting action should actually do, and why.

    The reason travels with the decision because it ends up in the audit trail,
    where "steady" alone would not say whether the schedule was about to open or
    had already been let down by something that turned its relay off.
    """

    action: str                      # "skip", "steady" or "pulse"
    drive_id: int | None = None      # the map to execute for a steady on
    outputs: tuple[int, ...] = ()    # what that map is expected to energise
    reason: str = ""


class WriteRequest(BaseModel):
    value: float | int | bool = Field(description="value to write")


class OverrideRequest(BaseModel):
    state: str = Field(description="one of: OCCUPIED, UNOCCUPIED, BYPASS, STANDBY, NO_OVERRIDE")


class BypassRequest(BaseModel):
    minutes: int = Field(ge=0, le=1080, description="device caps bypass at 1080 minutes")


class GroupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=256)
    week: dict[int, list[dict]] = Field(
        description='day 1 (Mon) to 7 (Sun) -> transitions; omit a day to close it'
    )


class DayRequest(BaseModel):
    transitions: list[dict] = Field(
        description='e.g. [{"time":"06:00","state":0},{"time":"18:00","state":1}]'
    )


class ExceptionRequest(BaseModel):
    name: str
    start_date: str = Field(description="ISO yyyy-mm-dd")
    end_date: str | None = Field(default=None, description="null means a single day")
    transitions: list[dict]
    scope: str = Field(default="global", description="device | zone | global")
    scope_ref: str = Field(default="*")


class UserRequest(BaseModel):
    username: str
    # No password field, deliberately. One is generated and returned once; see
    # POST /users. A caller-supplied password means the caller knows it.
    role: str = Field(description="admin | manager | tenant")
    display_name: str = ""
    zones: list[str] = Field(default_factory=list,
                             description="zones a tenant may act on; ignored for manager/admin")


class ChangePasswordRequest(BaseModel):
    current_password: str
    # The two-field confirmation is enforced in the browser, where a mismatch can
    # be shown against the field that is wrong. The server sees one value and
    # only cares that it is long enough.
    new_password: str = Field(min_length=8)


class ZonesRequest(BaseModel):
    zones: list[str]


class PasskeyRegisterRequest(BaseModel):
    credential: dict = Field(description="the browser's PublicKeyCredential, plus _challenge")
    label: str = Field(default="phone", max_length=60)


class PasskeyVerifyRequest(BaseModel):
    credential: dict


class ZoneRequest(BaseModel):
    zone: str = Field(min_length=1, description="zone name; free text, picked from existing")


class HolidayRequest(BaseModel):
    name: str
    rule_type: str = Field(description="fixed | range | floating")
    year: int | None = Field(default=None, description="null means every year")
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)
    end_month: int | None = Field(default=None, ge=1, le=12)
    end_day: int | None = Field(default=None, ge=1, le=31)
    week_of_month: int | None = Field(default=None, ge=1, le=5, description="5 means last")
    day_of_week: int | None = Field(default=None, ge=1, le=7, description="1=Mon..7=Sun")
    state: int = Field(default=1, description="0=Occupied, 1=Unoccupied, 3=Standby")
    scope: str = Field(default="global", description="global | zone | device")
    scope_ref: str = Field(default="*", description="zone name, or device id, for the above")


def create_app(cfg: Config, db_path: str = "data/bms.db") -> FastAPI:
    client = BacnetClient(cfg.bacnet, cfg.request_timeout_seconds,
                          concurrency=cfg.poll_concurrency)
    cache = Cache(stale_after=cfg.poll_interval_seconds * 3,
                  offline_after=cfg.offline_after_failures)
    store = Store(db_path)
    # Zones reads the store, so both must exist before anything that resolves one.
    # Doors and lighting triggers name zones too, and those zones are real
    # whether or not a thermostat happens to sit in one. Passed in so a floor
    # that only switches corridor lights can still be granted to a tenant.
    zones = Zones(
        cfg.devices,
        store,
        extra_zones=[
            *(t.zone for t in cfg.truportal.lighting_triggers),
            *(z for d in cfg.truportal.doors for z in d.zones),
        ],
    )
    poller = Poller(cfg, client, cache, zones, store)
    reconciler = Reconciler(cfg, client, store, zones)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await client.start()
        await poller.start()
        await reconciler.start(cfg.reconcile_interval_seconds)
        if truportal is not None:
            await truportal.start()
        try:
            yield
        finally:
            # Each step guarded separately. These ran as a bare sequence, so the
            # first failure skipped everything after it -- on 2026-08-04 a dark
            # thermostat aborted `reconciler.stop()` and the BACnet socket and
            # the SQLite connection were both left unclosed, with one line of
            # log to say so. Shutdown must not be all-or-nothing: a step that
            # cannot finish is worth a traceback, not the loss of the steps
            # behind it. Ordered so the network stops before the database it
            # writes into.
            for name, close in (
                ("truportal", truportal.stop if truportal is not None else None),
                ("reconciler", reconciler.stop),
                ("poller", poller.stop),
                ("bacnet client", client.stop),
            ):
                if close is None:
                    continue
                try:
                    await close()
                except (*BACNET_FAULTS, Exception):  # noqa: BLE001
                    log.exception("error stopping %s", name)
            try:
                store.close()
            except Exception:  # noqa: BLE001
                log.exception("error closing the database")

    app = FastAPI(title="BMS Gateway", version="0.1.0", lifespan=lifespan)
    auth = AuthStore(store)

    # Server-rendered pages resolve the session themselves rather than through the
    # `current_user` dependency, so the API-side block on an unchanged password
    # does not reach them -- a first-login account could still read the dashboard.
    # Done here so it covers every page, including ones added later, rather than
    # as a line in each route that someone will forget to copy.
    PAGE_PREFIXES = ("/ui/", "/t/")

    @app.middleware("http")
    async def force_password_change(request: Request, call_next):
        path = request.url.path
        is_page = path == "/" or path.startswith(PAGE_PREFIXES)
        if request.method == "GET" and is_page:
            token = request.cookies.get(COOKIE_NAME)
            user = auth.resolve_session(token) if token else None
            # Stashed so the page route does not resolve the same session a
            # second time. Two SQLite lookups per page load is cheap, but the
            # dashboard reloads itself every 15 seconds, so this is the hottest
            # path in the app and the saving is free.
            request.state.session_user = user
            if user is not None and user.must_change_password and path != "/ui/password":
                return RedirectResponse("/ui/password", status_code=303)
        return await call_next(request)
    throttle = LoginThrottle()
    # RP ID is the bare hostname of the public origin; the origin itself must
    # match exactly, scheme and all, or every assertion fails.
    origin = cfg.public_origin.rstrip("/")
    rp_id = origin.split("://", 1)[-1].split("/")[0].split(":")[0] if origin else ""
    passkeys = Passkeys(store, rp_id=rp_id, rp_name="16400 Ventura", origin=origin)

    tp_cfg = cfg.truportal
    truportal = (
        TruPortal(tp_cfg.host, tp_cfg.username, tp_cfg.password, verify_tls=tp_cfg.verify_tls)
        if tp_cfg.enabled and tp_cfg.host else None
    )

    def _device(device_id: int):
        for d in cfg.devices:
            if d.device_id == device_id:
                return d
        raise HTTPException(404, f"no device {device_id} in inventory")

    # Measured on firmware 01.01.16.00: no_BypassState follows a bypass write
    # somewhere between 0.8s and 1.9s, and clears within 1s.
    SETTLE_SECONDS = 2.0

    async def settle_and_refresh(device) -> None:
        """Re-read a device after commanding it, before answering the caller.

        Commands are written to `ni_*` points but the UI shows the `no_*`
        read-backs, which only the poll loop updates. Without this the page
        reloads against a cache entry up to a poll interval old, so the new state
        appears or not depending on where in the cycle the button was pressed.

        Refreshing from the wire rather than writing the expected value into the
        cache keeps the display honest: if the device did not take the command,
        the page says so instead of showing what we hoped for.
        """
        await asyncio.sleep(SETTLE_SECONDS)
        try:
            cache.record_success(device.device_id, await client.read_points(device))
        except DeviceUnreachable:
            pass  # the next scheduled poll will catch up

    # --- authentication ---------------------------------------------------------

    # Reachable while a password change is still owed. Anything else is refused:
    # a forced change that can be navigated around is not a forced change, and
    # the account is still holding a credential someone else chose and saw.
    PASSWORD_CHANGE_EXEMPT = frozenset({
        "/me", "/me/password", "/logout", "/login", "/ui/password", "/health", "/robots.txt",
    })

    def current_user(request: Request) -> User:
        token = request.cookies.get(COOKIE_NAME)
        user = auth.resolve_session(token) if token else None
        if user is None:
            raise HTTPException(401, "sign in required")
        if user.must_change_password and request.url.path not in PASSWORD_CHANGE_EXEMPT:
            raise HTTPException(
                403,
                {"error": "password change required", "code": "password_change_required",
                 "detail": "Set your own password before using the system."},
            )
        return user

    def require(role: str):
        """Dependency factory: caller must hold `role` or higher."""

        def dependency(user: User = Depends(current_user)) -> User:
            if not user.at_least(role):
                raise HTTPException(403, f"{role} role required")
            return user

        return dependency

    def require_device(device_id: int, user: User) -> Any:
        """Resolve a device and confirm this user is allowed to touch it."""
        device = _device(device_id)
        if not user.may_access_zone(zones.of(device)):
            # 404 rather than 403: a tenant has no business learning which other
            # device ids exist.
            raise HTTPException(404, f"no device {device_id} in inventory")
        return device

    def client_ip(request: Request) -> str:
        """The caller's real address, for throttling and the audit log.

        Behind a proxy `request.client.host` is the proxy itself, so every failed
        login on the internet would land in one throttle bucket and eight bad
        attempts from anyone would lock out everybody.

        The header is only trusted when `behind_proxy` is set. Trusting it
        unconditionally would be worse than not having it: a direct caller could
        forge an address per request and never trip the throttle at all.
        """
        if cfg.behind_proxy:
            forwarded = request.headers.get(cfg.client_ip_header)
            if forwarded:
                # X-Forwarded-For is a chain; the original client is leftmost.
                return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def _same_origin(request: Request) -> bool:
        """Reject cross-site state changes.

        SameSite=Lax already blocks the cross-site POST case in current browsers;
        this is the belt to that braces, and costs nothing.
        """
        origin = request.headers.get("origin")
        if origin is None:
            return True  # non-browser client (curl, scripts)
        return origin.rstrip("/") == str(request.base_url).rstrip("/")

    @app.middleware("http")
    async def guard_mutations(request: Request, call_next):
        if request.method in ("POST", "PUT", "DELETE", "PATCH") and not _same_origin(request):
            return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)

    @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
    async def login_form(next: str = "/") -> str:
        return render_login(next_url=next)

    @app.post("/login", include_in_schema=False)
    async def login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        next: str = Form("/"),
    ):
        client = client_ip(request)
        if throttle.blocked(username, client):
            store.log(username, "login.throttled", client, outcome="error")
            return HTMLResponse(
                render_login("Too many attempts. Wait a few minutes and try again.", next),
                status_code=429,
            )

        # ~286 ms of CPU-bound scrypt. Left on the event loop it would stall
        # every other request -- including the thermostat poll -- on each
        # login attempt, which an attacker could use as a denial of service.
        user = await asyncio.to_thread(auth.authenticate, username, password)
        if user is None:
            throttle.record_failure(username, client)
            store.log(username, "login.failed", client, outcome="error")
            # Never say which half was wrong.
            return HTMLResponse(
                render_login("Incorrect username or password.", next), status_code=401
            )

        throttle.clear(username, client)
        token = auth.create_session(user, request.headers.get("user-agent"))
        store.log(user.username, "login.ok", client)

        # Only allow relative redirects, or this becomes an open redirect.
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        # A first login on a password someone else issued goes one place.
        if user.must_change_password:
            target = "/ui/password"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            COOKIE_NAME, token,
            httponly=True, samesite="lax", secure=cfg.secure_cookies,
            max_age=SESSION_TTL_SECONDS, path="/",
        )
        return response

    @app.post("/logout", include_in_schema=False)
    async def logout(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        if token:
            # Resolve before revoking, so the audit trail records who left. A log
            # with login.ok and no matching logout cannot answer "was that session
            # still open when the door was unlocked?".
            user = auth.resolve_session(token)
            auth.revoke_session(token)
            if user:
                store.log(user.username, "logout", client_ip(request))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/me")
    async def me(user: User = Depends(current_user)) -> dict[str, Any]:
        return {
            **user.to_dict(),
            "passkeys_available": passkeys.configured,
            "has_passkey": passkeys.has_passkey(user.id) if passkeys.configured else False,
        }

    @app.post("/me/password")
    async def change_own_password(
        request: Request, body: ChangePasswordRequest,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Replace your own password, proving you know the current one.

        Changing a password revokes every session for the account, which is the
        point when the reason is a leak. That would include this browser, so a
        fresh session is issued to the caller -- otherwise the act of securing
        the account logs you out of the page you are standing on, and the most
        common reason to be here is a first login that cannot go anywhere else.
        """
        try:
            ok = await asyncio.to_thread(
                auth.change_own_password, user, body.current_password, body.new_password
            )
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        if not ok:
            store.log(user.username, "user.password_change.failed", client_ip(request),
                      outcome="error")
            raise HTTPException(403, "current password is incorrect")

        token = auth.create_session(user, request.headers.get("user-agent"))
        response = JSONResponse({"changed": True})
        response.set_cookie(
            COOKIE_NAME, token,
            httponly=True, samesite="lax", secure=cfg.secure_cookies,
            max_age=SESSION_TTL_SECONDS, path="/",
        )
        return response

    # --- passkeys ---------------------------------------------------------------
    #
    # Step-up verification for actions that open a door. A session proves someone
    # logged in, possibly weeks ago; a passkey assertion proves a verified person
    # is holding the device right now.

    @app.get("/passkeys")
    async def list_passkeys(user: User = Depends(current_user)) -> dict[str, Any]:
        if not passkeys.configured:
            return {"available": False, "reason": "requires https on a real hostname",
                    "credentials": []}
        return {
            "available": True,
            "credentials": [
                {"credential_id": c.credential_id, "label": c.label,
                 "created_at": c.created_at, "last_used_at": c.last_used_at}
                for c in passkeys.credentials_for(user.id)
            ],
        }

    @app.post("/passkeys/register/options")
    async def passkey_register_options(user: User = Depends(current_user)) -> Any:
        if not passkeys.configured:
            raise HTTPException(400, "passkeys require https on a real hostname")
        return json.loads(
            passkeys.registration_options(user.id, user.username, user.display_name)
        )

    @app.post("/passkeys/register", status_code=201)
    async def passkey_register(
        body: PasskeyRegisterRequest, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        try:
            credential_id = passkeys.register(
                user.id, body.credential, body.label, actor=user.username
            )
        except PasskeyError as err:
            raise HTTPException(400, str(err)) from err
        return {"credential_id": credential_id, "label": body.label}

    @app.delete("/passkeys/{credential_id}")
    async def passkey_delete(
        credential_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        if not passkeys.delete_credential(user.id, credential_id, actor=user.username):
            raise HTTPException(404, "no such passkey on this account")
        return {"deleted": credential_id}

    @app.post("/passkeys/verify/options")
    async def passkey_verify_options(user: User = Depends(current_user)) -> Any:
        try:
            return json.loads(passkeys.authentication_options(user.id))
        except PasskeyError as err:
            raise HTTPException(400, str(err)) from err

    @app.post("/passkeys/verify")
    async def passkey_verify(
        body: PasskeyVerifyRequest, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        try:
            passkeys.verify(user.id, body.credential, actor=user.username)
        except PasskeyError as err:
            raise HTTPException(400, str(err)) from err
        store.log(user.username, "passkey.verified")
        return {"verified": True, "valid_for_seconds": VERIFICATION_WINDOW_SECONDS}

    def require_recent_verification(user: User) -> None:
        """Gate for anything that physically opens a door.

        Skipped entirely when passkeys are unavailable -- on plain HTTP the
        browser refuses the API, and refusing the action instead would mean the
        feature simply never works rather than degrading.
        """
        if not passkeys.configured:
            return
        if not passkeys.has_passkey(user.id):
            raise HTTPException(
                403,
                {"error": "no passkey registered", "code": "passkey_required",
                 "detail": "Register this device before unlocking doors."},
            )
        if not passkeys.recently_verified(user.id):
            raise HTTPException(
                401,
                {"error": "verification required", "code": "verify_required",
                 "detail": "Confirm with Face ID or your fingerprint."},
            )

    @app.get("/t/{device_id}", include_in_schema=False)
    async def tenant(request: Request, device_id: int):
        """Mobile bypass page — the one screen a tenant ever needs.

        Deliberately separate from the operator UI: different audience, different
        device, different interaction. Sends an unauthenticated visitor to the
        login form rather than a bare 401, because this is a page a person opens
        from a bookmark, not an API call.
        """
        token = request.cookies.get(COOKIE_NAME)
        user = auth.resolve_session(token) if token else None
        if user is None:
            return RedirectResponse(f"/login?next=/t/{device_id}", status_code=303)

        device = require_device(device_id, user)
        state = cache.get(device_id)
        access = await access_buttons(user)

        return HTMLResponse(render_tenant(
            device_id,
            device.name,
            state.to_dict(cfg.poll_interval_seconds * 3) if state else {},
            passkeys_available=passkeys.configured,
            has_passkey=passkeys.has_passkey(user.id) if passkeys.configured else False,
            doors=access["doors"],
            lighting=access["lighting"],
        ))

    @app.get("/robots.txt", include_in_schema=False)
    async def robots() -> PlainTextResponse:
        """Refuse every crawler, at the origin.

        Cloudflare can block AI and search bots at the edge, but this states it
        independently: a well-behaved crawler that reaches the origin by any
        other route still gets told no, and it keeps the policy with the
        application rather than in a dashboard someone has to remember.

        Not a security control -- everything here needs a session anyway, so a
        crawler only ever sees the login page. This is about not having a
        building's control system turn up in search results.
        """
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        devices = cache.all()
        online = sum(1 for d in devices if d.online)
        return {
            "status": "ok" if online == len(devices) else "degraded",
            "devices_total": len(devices),
            "devices_online": online,
            "unstable": sum(1 for d in devices if d.unstable),
            "poll_interval_seconds": cfg.poll_interval_seconds,
            # Reported from the live client, not from cfg: the point is to show
            # what the process is doing, so a setting that failed to reach the
            # client cannot be mistaken for one that took effect. A tuned value
            # silently overridden is otherwise indistinguishable from a tuning
            # that did nothing -- which is how `request_timeout_seconds: 5`
            # quietly kept BACnet's retries switched off.
            "poll_concurrency": client.concurrency,
            "offline_after_failures": cfg.offline_after_failures,
            "request_timeout_seconds": cfg.request_timeout_seconds,
            "retry_budget_seconds": cfg.bacnet.retry_budget_seconds,
            # Whether the client-IP header is believed. Reported because the
            # login throttle keys on whatever client_ip() returns, so this single
            # flag decides whether every request behind a tunnel shares one
            # bucket or gets its own -- and a test cannot tell a safe default
            # from a broken throttle without knowing it.
            "behind_proxy": cfg.behind_proxy,
            # Same reasoning as poll_concurrency: a history that silently stopped
            # recording looks exactly like one that was never switched on, and
            # the difference only becomes visible when somebody needs the data
            # and it is not there. `newest` going stale is the signal.
            "history": {
                "interval_seconds": cfg.history_interval_seconds,
                "retention_days": cfg.history_retention_days,
                **store.reading_span(),
            },
        }

    @app.get("/points")
    async def points(user: User = Depends(current_user)) -> list[dict[str, Any]]:
        """The point map, so a UI can render without hardcoding instance numbers."""
        return [
            {
                "key": p.key,
                "objid": p.objid,
                "writable": p.writable,
                "units": p.units,
                "description": p.description,
                "enum": {e.name: e.value for e in p.enum} if p.enum else None,
                "limits": SETPOINT_LIMITS.get(p.key),
            }
            for p in POINTS
        ]

    @app.get("/devices")
    async def devices(user: User = Depends(current_user)) -> list[dict[str, Any]]:
        # Tenants only ever see their own zones.
        return [d for d in cache.to_dict() if user.may_access_zone(d["zone"])]

    @app.get("/devices/{device_id}")
    async def device(device_id: int, user: User = Depends(current_user)) -> dict[str, Any]:
        require_device(device_id, user)
        state = cache.get(device_id)
        if state is None:
            raise HTTPException(404, f"no device {device_id}")
        return state.to_dict(cfg.poll_interval_seconds * 3)

    @app.get("/devices/{device_id}/history")
    async def device_history(device_id: int, hours: float = 24.0,
                             user: User = Depends(current_user)) -> dict[str, Any]:
        """Sampled history for one suite.

        Gated by `require_device` like every other per-device route. This is a
        record of when a suite was occupied, when someone was standing at the
        thermostat, and how warm they keep it -- more revealing about the tenant
        than the live reading it comes from, so it gets the same zone check and
        not a weaker one.
        """
        require_device(device_id, user)
        since = time.time() - max(0.0, hours) * 3600
        return {
            "device_id": device_id,
            "hours": hours,
            "samples": store.readings(device_id=device_id, since=since),
        }

    @app.post("/devices/{device_id}/points/{key}")
    async def write_point(device_id: int, key: str, body: WriteRequest,
                          user: User = Depends(require("manager"))) -> dict[str, Any]:
        device = require_device(device_id, user)
        point = BY_KEY.get(key)
        if point is None:
            raise HTTPException(404, f"unknown point {key!r}")
        if not point.writable:
            raise HTTPException(400, f"{key} is read-only")

        value: Any = body.value
        # Clamp rather than reject: a tenant nudging a setpoint should not get an
        # error page, and unbounded setpoints are how pipes freeze.
        was_clamped = False
        if key in SETPOINT_LIMITS:
            lo, hi = SETPOINT_LIMITS[key]
            clamped = min(hi, max(lo, float(value)))
            if clamped != float(value):
                log.info("clamped %s %s -> %s for %s", key, value, clamped, device.name)
                was_clamped = True
            value = clamped

        # What the audit needs to answer "who changed this, and what did it do to
        # the person in the room". Captured before the write, because the write
        # is what destroys it.
        #
        # The occupant fields are here for a specific reason. Writing a setpoint
        # makes the thermostat drop the occupant's own adjustment -- on
        # 2026-09-08 a write of the Standby setpoints cleared the sliders in
        # eleven occupied suites at once, and the only reason that was traceable
        # afterwards was a login line and the poller noticing the after-effect.
        # A tenant asking why their setting vanished should be answerable from
        # this row alone.
        state = cache.get(device_id)
        values = state.values if state else {}
        before = values.get(key)
        detail = {
            "point": key,
            "requested": body.value,
            "written": value,
            "previous": before,
            "clamped": was_clamped,
            "occupant_heat_adjust": values.get("heat_adjust"),
            "occupant_cool_adjust": values.get("cool_adjust"),
        }

        try:
            await client.write_point(device, point, value)
        except DeviceUnreachable as err:
            # The device sometimes applies a value and then fails to acknowledge
            # it, so neither the log nor the response may claim the write was
            # rejected. Both say the outcome is unknown and let the next poll
            # report what actually happened -- and the row is written either way,
            # because a write that may have landed is exactly the one someone
            # will need to find later.
            store.log(user.username, "point.write", device.name,
                      {**detail, "error": str(err), "outcome": "unknown"},
                      outcome="error")
            raise HTTPException(
                503,
                {
                    "error": str(err),
                    "outcome": "unknown",
                    "detail": "the write may or may not have been applied; "
                    "poll state to confirm",
                },
            ) from err

        store.log(user.username, "point.write", device.name, detail)
        cache.apply_local_write(device_id, key, value)
        return {"device_id": device_id, "point": key, "written": value}

    @app.post("/devices/{device_id}/override")
    async def override(device_id: int, body: OverrideRequest,
                       user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Force occupancy. Set NO_OVERRIDE to hand control back to the schedule.

        Manager-only: unlike bypass this does not expire, so a stray tap would
        leave a floor conditioned indefinitely.
        """
        device = require_device(device_id, user)
        try:
            state = OccupancyState[body.state.upper()]
        except KeyError:
            raise HTTPException(
                400, f"state must be one of {[e.name for e in OccupancyState]}"
            ) from None

        # ni_OccManCom is inert until Cfg_Thermostat_Override is enabled: the write
        # succeeds, the point reads back the new value, and effective occupancy
        # never moves. Enable the gate first, and drop it again when handing
        # control back, so the device is left as it was found.
        try:
            releasing = state is OccupancyState.NO_OVERRIDE
            if not releasing:
                await client.write_point(device, BY_KEY["network_override_enable"], 1)
            await client.write_point(device, BY_KEY["occupancy_override"], int(state))
            if releasing:
                await client.write_point(device, BY_KEY["network_override_enable"], 0)
        except DeviceUnreachable as err:
            raise HTTPException(503, str(err)) from err

        cache.apply_local_write(device_id, "occupancy_override", int(state))
        cache.apply_local_write(device_id, "network_override_enable", 0 if releasing else 1)
        await settle_and_refresh(device)
        return {"device_id": device_id, "override": state.name}

    @app.post("/devices/{device_id}/bypass")
    async def bypass(device_id: int, body: BypassRequest,
                     user: User = Depends(current_user)) -> dict[str, Any]:
        """Timed occupancy bypass -- the 'I'm here now' path for a tenant.

        The duration comes from Cfg_Thermostat_BypOverrideTime, *not* from
        ni_BypassValue. Writing only the latter -- which is what the point naming
        suggests -- is accepted and then ignored, and every bypass runs for
        whatever the config point holds. Verified on firmware 01.01.16.00.

        Order matters: write the duration before enabling, or the device starts a
        timer with whatever value was there previously.

        Open to tenants because it expires by itself: the worst a stray tap costs
        is a few hours of conditioning in a room they already have access to.
        """
        device = require_device(device_id, user)
        try:
            if body.minutes > 0:
                await client.write_point(
                    device, BY_KEY["bypass_duration_cfg"], float(body.minutes)
                )
            # Kept consistent with the config point even though the device does not
            # read it for duration, so the two never disagree on inspection.
            await client.write_point(device, BY_KEY["bypass_minutes"], float(body.minutes))
            await client.write_point(
                device, BY_KEY["bypass_enable"], 1 if body.minutes > 0 else 0
            )
        except DeviceUnreachable as err:
            raise HTTPException(503, str(err)) from err

        cache.apply_local_write(device_id, "bypass_minutes", float(body.minutes))
        cache.apply_local_write(device_id, "bypass_enable", 1 if body.minutes > 0 else 0)
        await settle_and_refresh(device)

        values = (cache.get(device_id).values if cache.get(device_id) else {})
        return {
            "device_id": device_id,
            "bypass_minutes": body.minutes,
            # Report what the device says, not what was asked for.
            "active": bool(values.get("bypass_active")),
            "remaining_minutes": values.get("bypass_remaining_minutes"),
        }

    @app.post("/zones/{zone}/bypass")
    async def zone_bypass(zone: str, body: BypassRequest,
                          user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Timed occupancy for every device in a zone -- a showing, or contractors.

        Deliberately bypass rather than an occupancy override, and deliberately
        not a schedule change. An empty suite that somebody forgot to close again
        is the failure that costs money here, and a bypass is the only one of the
        three that ends on its own. Opening the schedule, or forcing occupancy
        with ni_OccManCom, both last until a person remembers.

        Manager-only even though the per-device bypass is open to tenants: this
        one conditions a whole floor, and no tenant has a floor.

        Partial success is reported, not raised. Twelve suites on a Wi-Fi mesh
        means the occasional unreachable unit, and failing the whole request
        would leave the ones that did take it bypassed with nothing saying so.
        """
        if zone in ("", "*"):
            raise HTTPException(400, "name a single zone")
        members = [d for d in cfg.devices if zones.of(d) == zone]
        if not members:
            raise HTTPException(
                404, f"no devices in zone {zone!r}; zones in use: "
                f"{', '.join(zones.known())}")

        started, failed = [], []
        for device in members:
            try:
                if body.minutes > 0:
                    await client.write_point(
                        device, BY_KEY["bypass_duration_cfg"], float(body.minutes))
                await client.write_point(
                    device, BY_KEY["bypass_minutes"], float(body.minutes))
                await client.write_point(
                    device, BY_KEY["bypass_enable"], 1 if body.minutes > 0 else 0)
                cache.apply_local_write(device.device_id, "bypass_minutes",
                                        float(body.minutes))
                cache.apply_local_write(device.device_id, "bypass_enable",
                                        1 if body.minutes > 0 else 0)
                started.append(device.device_id)
            except DeviceUnreachable as err:
                failed.append({"device_id": device.device_id, "error": str(err)})

        store.log(user.username, "zone.bypass", zone,
                  {"minutes": body.minutes, "started": started, "failed": failed},
                  outcome="error" if failed else "ok")
        return {
            "zone": zone,
            "minutes": body.minutes,
            "released": body.minutes == 0,
            "devices": started,
            "failed": failed,
        }

    @app.get("/devices/{device_id}/schedule")
    async def schedule(device_id: int, user: User = Depends(current_user)) -> dict[str, Any]:
        device = require_device(device_id, user)
        try:
            weekly = await client.read_weekly_schedule(device, "schedule,2")
        except Exception as err:  # noqa: BLE001
            raise HTTPException(503, str(err)) from err

        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        return {
            "device_id": device_id,
            "weekly": {
                day: [
                    {
                        "time": f"{tv.time[0]:02d}:{tv.time[1]:02d}",
                        "state": int(tv.value.get_value()),
                    }
                    for tv in (entry.daySchedule or [])
                ]
                for day, entry in zip(days, weekly)
            },
        }

    @app.get("/devices/{device_id}/calendars")
    async def calendars(device_id: int,
                        user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Holiday lists. Chapter 10 of the vendor guide claims these are
        unsupported; they work, including floating weekNDay rules."""
        device = _device(device_id)
        out = {}
        for i in range(3, 13):
            objid = f"calendar,{i}"
            try:
                out[objid] = await client.read_calendar(device, objid)
            except Exception as err:  # noqa: BLE001
                out[objid] = {"error": str(err)}
        return {"device_id": device_id, "calendars": out}

    # --- intent: holidays -------------------------------------------------------

    @app.get("/holidays")
    async def list_holidays(zone: str | None = None, year: int | None = None,
                            user: User = Depends(current_user)) -> list[dict]:
        from datetime import date

        year = year or date.today().year
        return [
            {
                **h.to_dict(),
                "description": describe(h, year),
                "dates": [str(d) for d in occurrences(h, year)],
            }
            for h in store.holidays(zone=zone, enabled_only=False)
        ]

    @app.post("/holidays", status_code=201)
    async def add_holiday(body: HolidayRequest,
                          user: User = Depends(require("manager"))) -> dict[str, Any]:
        if body.rule_type not in ("fixed", "range", "floating"):
            raise HTTPException(400, "rule_type must be fixed, range or floating")
        holiday_id = store.add_holiday(actor="api", **body.model_dump())
        return {"id": holiday_id, "reconcile_required": True}

    @app.delete("/holidays/{holiday_id}")
    async def delete_holiday(holiday_id: int,
                             user: User = Depends(require("manager"))) -> dict[str, Any]:
        if not store.delete_holiday(holiday_id, actor="api"):
            raise HTTPException(404, f"no holiday {holiday_id}")
        return {"deleted": holiday_id, "reconcile_required": True}

    @app.post("/holidays/seed-us-federal", status_code=201)
    async def seed_us_federal(user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Load a starting set of US federal holidays as reusable rules."""
        existing = {h.name for h in store.holidays(enabled_only=False)}
        added = [
            store.add_holiday(actor="api", **spec)
            for spec in US_FEDERAL_DEFAULTS
            if spec["name"] not in existing
        ]
        return {"added": len(added), "skipped": len(US_FEDERAL_DEFAULTS) - len(added)}

    # --- intent: setpoints ------------------------------------------------------

    @app.put("/intent/setpoints/{scope}/{scope_ref}/{point_key}")
    async def set_setpoint_intent(
        scope: str, scope_ref: str, point_key: str, body: WriteRequest,
        user: User = Depends(require("manager")),
    ) -> dict[str, Any]:
        if scope not in ("device", "zone", "global"):
            raise HTTPException(400, "scope must be device, zone or global")
        if point_key not in SETPOINT_LIMITS:
            raise HTTPException(400, f"{point_key} is not a settable setpoint")
        # Refused rather than clamped, unlike a direct point write. Intent is
        # re-applied every reconcile, and a stored 70 that is written as 75 forever
        # would leave the record and the device permanently disagreeing about what
        # somebody asked for.
        lo, hi = SETPOINT_LIMITS[point_key]
        if not lo <= float(body.value) <= hi:
            raise HTTPException(400, f"{point_key} must be between {lo:g} and {hi:g}")
        # The person, not "api": the audit exists to answer who asked for this.
        store.set_setpoint(scope, scope_ref, point_key, float(body.value),
                           actor=user.username)
        return {"scope": scope, "ref": scope_ref, "point": point_key, "value": body.value}

    # --- reconcile --------------------------------------------------------------

    @app.get("/reconcile")
    async def reconcile_status(user: User = Depends(require("manager"))) -> dict[str, Any]:
        return reconciler.status

    @app.post("/reconcile")
    async def reconcile_now(user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Push intent to every device now instead of waiting for the next cycle."""
        results = await reconciler.reconcile_all(actor=user.username)
        return {
            "devices": [r.to_dict() for r in results],
            "ok": all(r.ok for r in results),
        }

    @app.get("/audit")
    async def audit(limit: int = 100,
                    user: User = Depends(require("manager"))) -> list[dict[str, Any]]:
        return store.recent_audit(limit)

    # --- doors and lighting -----------------------------------------------------

    def _door(door_id: int, user: User):
        """Resolve a configured door and check this user may open it.

        Managers and admins are never zone-scoped. A tenant needs the door to
        list '*' or one of their zones; an empty list therefore means
        manager-only, which is how the unused test door is kept off the tenant
        page while staying available for verification.
        """
        door = next((d for d in cfg.truportal.doors if d.id == door_id), None)
        if door is None:
            raise HTTPException(404, f"no door {door_id}")
        if user.at_least("manager"):
            return door
        if "*" in door.zones or any(z in door.zones for z in user.zones):
            return door
        raise HTTPException(404, f"no door {door_id}")

    def _visible_doors(user: User) -> list:
        out = []
        for d in cfg.truportal.doors:
            if user.at_least("manager") or "*" in d.zones or any(z in d.zones for z in user.zones):
                out.append(d)
        return out

    def _visible_triggers(user: User) -> list:
        out = []
        for t in cfg.truportal.lighting_triggers:
            if not user.at_least(t.role):
                continue
            # A tenant only gets the action for a zone they hold; managers get
            # everything, including the building-wide maintenance action.
            if user.at_least("manager") or t.zone == "*" or t.zone in user.zones:
                out.append(t)
        return out

    async def access_buttons(user: User) -> dict[str, list[dict[str, Any]]]:
        """The doors and lighting actions to draw for this user.

        Shared by the tenant page and the dashboard so the two cannot drift into
        offering different doors to the same person. Durations come from the
        panel, so a button can never advertise a period the hardware is not set
        to, and a panel that is unreachable means no buttons rather than a page
        that fails to render.
        """
        if truportal is None:
            return {"doors": [], "lighting": []}

        # Doors come from config, so they are listed whether or not the panel
        # answers -- and the unlock itself would fail loudly if it were down.
        doors = [{"id": d.id, "name": d.name} for d in _visible_doors(user)]

        # Only the *labels* need the panel. Bounded, because the SOAP client
        # waits 20s per call and inventory makes three: an unreachable panel
        # would otherwise hold up a page that every sign-in lands on, and the
        # dashboard reloads itself every 15 seconds. A warm cache returns
        # immediately, so this budget only ever bites when something is wrong.
        by_id: dict[int, Any] = {}
        panel_answered = True
        try:
            inventory = await asyncio.wait_for(truportal.inventory(), ACCESS_UI_BUDGET)
            by_id = {t.id: t for t in inventory["triggers"]}
        except (TruPortalError, asyncio.TimeoutError) as err:
            panel_answered = False
            log.warning("could not read lighting actions: %s", err)

        lighting: list[dict[str, Any]] = []
        for cfg_t in _visible_triggers(user):
            dev = by_id.get(cfg_t.id)
            if dev is None and panel_answered:
                # The panel replied and does not have this action: the config is
                # wrong, and a button that can only fail helps nobody.
                log.warning("configured lighting trigger %s is not on the panel", cfg_t.id)
                continue
            # A panel that did not answer is different -- the action probably
            # still exists, firing it does not depend on the inventory, and a
            # generic label claims no duration the hardware might not be set to.
            seconds = dev.duration_seconds if dev else None
            lighting.append({
                "id": cfg_t.id,
                "name": dev.name if dev else "Lights on",
                "duration": dev.duration_text if dev else None,
                # Decided here rather than in each page, so the tenant page and
                # the dashboard cannot disagree about which buttons are cheap.
                # Unknown counts as long: that only happens when the panel did
                # not answer, and guessing "cheap" about an action whose cost we
                # could not read is the wrong way to be wrong.
                "hold": seconds is None or seconds >= LONG_LIGHTING_SECONDS,
            })

        return {"doors": doors, "lighting": lighting}

    async def _fire_zone_lights(user: User) -> str | None:
        """Turn on the lights for a tenant's own floor, best effort.

        Called alongside a door unlock, because someone arriving after hours
        needs the door *and* the corridor. Never fails the unlock: standing
        outside in the dark is better than standing outside a locked door.

        Strictly the caller's own zone. This also matched `at_least("manager")`
        once, which meant every privileged unlock fired whichever tenant trigger
        was configured first -- floor-2, for any door in the building. There is
        no way to infer the right floor for someone who is not zone-scoped: a
        door records who may use it, not where it is. So they get the explicit
        button rather than an arbitrary guess, and the corridors keep their
        always-on corner lamps regardless.

        Guarded exactly like the button, and for the same reason. This path went
        unguarded when the button's guard was written, and on 2026-08-28 a tenant
        badging in at 13:46 pulsed a floor the schedule had lit at 07:30; the
        trailing edge ten minutes later darkened that corridor until the next
        morning. An unlock is the one press nobody chooses to make -- it comes
        with the door -- so it is the last one that should be able to do that.
        """
        for t in cfg.truportal.lighting_triggers:
            if t.role != "tenant" or t.zone == "*" or t.zone not in user.zones:
                continue
            plan = await _lighting_plan(t.id)
            if plan.action == "skip":
                # Still the zone: the caller's promise is a lit corridor, and it
                # is lit. Recorded even so, because a night with no lighting line
                # against the unlocks should mean nothing fired, not that firing
                # was skipped silently.
                store.log(user.username, "lighting.skipped", t.zone,
                          {"trigger_id": t.id, "via": "door.unlock", "reason": plan.reason})
                return t.zone
            try:
                plan = await _run_lighting_plan(t.zone, t.id, plan)
            except TruPortalError as err:
                log.warning("could not light %s after unlock: %s", t.zone, err)
                return None
            # Audited like any other physical act. Being a side effect rather
            # than a button press is exactly why it needs its own record --
            # otherwise the lights come on with nothing to say who or why.
            store.log(user.username, "lighting.on", t.zone,
                      {"trigger_id": t.id, "via": "door.unlock", "reason": plan.reason,
                       **({"steady_via_map": plan.drive_id} if plan.action == "steady" else {})})
            return t.zone
        return None

    def _require_truportal():
        if truportal is None:
            raise HTTPException(503, "access control is not configured")

    @app.get("/doors")
    async def list_doors(user: User = Depends(current_user)) -> dict[str, Any]:
        _require_truportal()
        return {
            "doors": [
                {"id": d.id, "name": d.name} for d in _visible_doors(user)
            ],
            "verification_required": passkeys.configured,
        }

    @app.post("/doors/{door_id}/unlock")
    async def unlock_door(door_id: int, user: User = Depends(current_user)) -> dict[str, Any]:
        """Momentary unlock — the panel relocks it after its own grant time.

        Gated behind a passkey assertion because this physically opens a
        building. Everything else here can be undone; a door that opened cannot.
        """
        _require_truportal()
        door = _door(door_id, user)
        require_recent_verification(user)

        try:
            await truportal.grant_access(door.id)
        except TruPortalError as err:
            store.log(user.username, "door.unlock", door.name, {"error": str(err)},
                      outcome="error")
            raise HTTPException(503, f"could not reach the door controller: {err}") from err

        store.log(user.username, "door.unlock", door.name, {"door_id": door.id})
        lit = await _fire_zone_lights(user)
        return {"door": door.name, "unlocked": True, "lights": lit}

    @app.get("/lighting")
    async def list_lighting(user: User = Depends(current_user)) -> dict[str, Any]:
        _require_truportal()
        try:
            inventory = await truportal.inventory()
        except TruPortalError as err:
            raise HTTPException(503, str(err)) from err

        by_id = {t.id: t for t in inventory["triggers"]}
        out = []
        for cfg_t in _visible_triggers(user):
            device = by_id.get(cfg_t.id)
            if device is None:
                log.warning("configured lighting trigger %s is not on the panel", cfg_t.id)
                continue
            out.append({
                "id": cfg_t.id,
                "name": device.name,
                # From the panel, so a button can never advertise a duration the
                # hardware is not actually set to.
                "duration": device.duration_text,
                "zone": cfg_t.zone,
                "role": cfg_t.role,
                "self_firing": device.self_firing,
            })
        return {"actions": out}

    def _drive_map(triggers: list, schedule_id: int, outputs: tuple[int, ...]):
        """The action map that this schedule uses to drive these same relays on.

        Read from the panel rather than configured: a map declares the schedule
        that drives it (`QryScheduleInWindow / QryIs`) and the outputs its
        `CmdOutputOn` energises, so the pairing is discovered, not assumed.
        """
        return next(
            (t for t in triggers
             if t.driven_by_schedule == schedule_id and set(t.turns_on) & set(outputs)),
            None,
        )

    async def _lighting_plan(trigger_id: int) -> LightingPlan:
        """Decide what firing this lighting action should actually do.

        `ExecuteSystemActionMap` **bypasses the action map's own conditions** --
        established by testing, twice. On the panel, trigger 7 carries
        `QryScheduleInWindow / QryIsNot / EntityID 2`: fire only while the "Lights
        3rd Floor" schedule is *not* in effect. That condition is evaluated when
        the physical input fires the trigger and skipped entirely when we invoke
        it over SOAP, so the guard protecting the wall button does not protect us.

        We apply the same condition here, read from the panel's own configuration
        rather than assumed: which schedule guards the action comes from the map,
        and the schedule's days and hours come from `GetSchedules`.

        Relay state answers only one question, and only inside the window. It
        cannot say *who* lit a corridor -- the schedule and our own pulse energise
        the same relay identically -- so after hours it is never consulted, and a
        second press extends a running pulse rather than being swallowed as
        "already on". But a relay reading *off* while its schedule is in effect is
        a state nobody asked for, whatever produced it, and that reading is worth
        acting on.

        Returns one of:

        ``skip``
            The schedule has the floor lit and the relay agrees. Firing the pulse
            would drive the relay on and, at the end of its duration, **off** --
            against a schedule that wanted it on for hours yet. The harm is the
            trailing edge.

        ``steady``, with the map to execute and the outputs to expect
            Either the pulse would still be running when the schedule takes over,
            or the schedule is already in effect and its relay is off. Both want
            the same remedy. The schedule's own map drives the relay with a
            one-shot `CmdOutputOn` at its rising edge and never re-asserts it, so
            executing that map gives a steady on with no trailing edge of ours,
            and the schedule's falling edge still switches it off that evening.

        ``pulse``
            Ordinary case, and the fallback whenever the panel cannot be asked or
            the reasoning does not apply: someone in an unlit stairwell is worse
            than lights that switch off later.
        """
        try:
            inventory = await asyncio.wait_for(truportal.inventory(), ACCESS_UI_BUDGET)
        except (TruPortalError, asyncio.TimeoutError) as err:
            log.warning("could not read the panel before firing %s: %s", trigger_id, err)
            return LightingPlan("pulse", reason="the panel would not answer")

        triggers = inventory["triggers"]
        action = next((t for t in triggers if t.id == trigger_id), None)
        if action is None or action.guarded_by_schedule is None:
            return LightingPlan("pulse", reason="no schedule guards this action")

        schedule = inventory.get("schedules", {}).get(action.guarded_by_schedule)
        if schedule is None:
            log.warning("action %s is guarded by schedule %s, which the panel did not "
                        "return", trigger_id, action.guarded_by_schedule)
            return LightingPlan("pulse", reason="the guarding schedule is unreadable")
        if schedule.uses_holidays:
            # Evaluating a holiday group is not implemented, and guessing would be
            # wrong on exactly the days someone is most likely to be here alone.
            log.warning("schedule %s (%s) defers to a holiday group, which is not "
                        "evaluated here -- firing without the guard",
                        schedule.id, schedule.name)
            return LightingPlan("pulse", reason="the schedule defers to a holiday group")

        # The panel keeps its own clock; this compares against the gateway's. Both
        # sit in the building on the same wall time, and an error would have to
        # exceed the pulse duration to change any decision below.
        now = datetime.now()
        drive = _drive_map(triggers, schedule.id, action.outputs)

        if schedule.in_window(now):
            # The one place the relay is worth reading. On 2026-08-28 a tenant's
            # door unlock pulsed floor 3 at 13:46, its trailing edge took the
            # corridor down at 13:56, and the schedule -- having fired its
            # one-shot CmdOutputOn at 07:30 -- never re-asserted. The button could
            # not recover it either: skipping on the schedule alone assumes a lit
            # relay it never checked, and told the person it was already on.
            lit = await _outputs_are_on(action.outputs)
            if lit is False:
                if drive is not None:
                    return LightingPlan("steady", drive.id, drive.turns_on,
                                        "the schedule is in effect but the relay reads off")
                # Nothing to re-drive it with, so a pulse is the best on offer.
                # Its trailing edge only returns the relay to the off state it is
                # already in, which is why the usual objection does not apply.
                log.warning("%s reads off while %s is in effect, and no map drives its "
                            "outputs on -- pulsing instead", action.name, schedule.name)
                return LightingPlan("pulse", reason="the relay reads off and no map drives it")
            # True, or None when the panel would not say. Unknown counts as lit:
            # inside the window that is overwhelmingly the likely state, and it is
            # firing on a bad guess that costs an afternoon of daylight.
            return LightingPlan("skip", reason="schedule in effect")

        if action.duration_seconds:
            opens = schedule.next_start_after(now)
            if opens is not None and opens <= now + timedelta(seconds=action.duration_seconds):
                if drive is not None:
                    return LightingPlan("steady", drive.id, drive.turns_on,
                                        "the schedule is about to open")
                log.warning("%s would still be pulsing when schedule %s opens, and no "
                            "map drives its outputs on -- pulsing anyway",
                            action.name, schedule.name)
        return LightingPlan("pulse", reason="outside the schedule")

    async def _outputs_are_on(outputs: tuple[int, ...]) -> bool | None:
        """Whether every one of these relays reads on. None if unreachable."""
        if not outputs:
            return None
        try:
            live = await asyncio.wait_for(truportal.status(), ACCESS_UI_BUDGET)
        except (TruPortalError, asyncio.TimeoutError) as err:
            log.warning("could not read output state: %s", err)
            return None
        return all(bool(live.outputs.get(o)) for o in outputs)

    async def _run_lighting_plan(zone: str, trigger_id: int, plan: LightingPlan) -> LightingPlan:
        """Carry out a plan and report what actually happened.

        Both ways a corridor lights up -- the button and a door unlock -- need
        the same execution and the same fallback, so it lives in one place rather
        than being written twice and drifting apart. Raises `TruPortalError`; what
        that means differs between the callers, so neither is decided here.
        """
        await truportal.execute_trigger(
            plan.drive_id if plan.action == "steady" else trigger_id)
        if plan.action != "steady":
            return plan

        # Executing a map over SOAP runs its rising-edge commands: confirmed on
        # 2026-08-28, when ExecuteSystemActionMap(3) took output 42 from 0 to 1
        # and held it. These maps also carry a falling-edge CmdOutputOff, and if
        # that ever comes through as well the relay reads off here and the person
        # still needs light -- so fall back to the ordinary pulse.
        if await _outputs_are_on(plan.outputs) is False:
            log.warning("driving %s steady via map %s left its outputs off; falling "
                        "back to the pulse", zone, plan.drive_id)
            await truportal.execute_trigger(trigger_id)
            return LightingPlan("pulse", reason="the steady drive did not take")
        return plan

    @app.post("/lighting/{trigger_id}")
    async def fire_lighting(trigger_id: int, user: User = Depends(current_user)) -> dict[str, Any]:
        _require_truportal()
        trigger = next((t for t in _visible_triggers(user) if t.id == trigger_id), None)
        if trigger is None:
            raise HTTPException(404, f"no lighting action {trigger_id}")

        plan = await _lighting_plan(trigger_id)

        if plan.action == "skip":
            # Deliberately a success, not an error: the lights are on, which is
            # what the person wanted. Firing would have turned them off later.
            store.log(user.username, "lighting.skipped", trigger.zone,
                      {"trigger_id": trigger_id, "reason": plan.reason})
            return {"triggered": None, "already_on": True,
                    "detail": "The lights are already on, so nothing was changed."}

        try:
            plan = await _run_lighting_plan(trigger.zone, trigger_id, plan)
        except TruPortalError as err:
            raise HTTPException(503, str(err)) from err

        # Zone as the target, id in the detail, matching door.unlock. A log line
        # reading "lighting.on 7" makes a reader go and find the config to learn
        # what lit up.
        store.log(user.username, "lighting.on", trigger.zone,
                  {"trigger_id": trigger_id, "reason": plan.reason,
                   **({"steady_via_map": plan.drive_id} if plan.action == "steady" else {})})
        # Not "hold": these buttons already use that word for hold-to-press.
        return {"triggered": trigger_id, "already_on": False,
                "steady": plan.action == "steady"}

    @app.get("/access/status")
    async def access_status(user: User = Depends(require("manager"))) -> dict[str, Any]:
        _require_truportal()
        try:
            status = await truportal.status()
            inventory = await truportal.inventory()
        except TruPortalError as err:
            raise HTTPException(503, str(err)) from err

        names = {d.id: d.name for d in inventory["doors"]}
        out_names = {o.id: o.name for o in inventory["outputs"]}
        return {
            "doors": [
                {"id": i, "name": names.get(i, str(i)),
                 "contact": s.get("contactStatus"), "held": s.get("heldAlarm"),
                 "forced": s.get("forcedAlarm"), "online": s.get("online")}
                for i, s in sorted(status.doors.items())
            ],
            "outputs": [
                {"id": i, "name": out_names.get(i, str(i)), "on": bool(v)}
                for i, v in sorted(status.outputs.items())
                if i in out_names
            ],
        }

    # --- zones ------------------------------------------------------------------

    @app.get("/zones")
    async def list_zones(user: User = Depends(current_user)) -> dict[str, Any]:
        return {
            "zones": zones.known(),
            "devices": {
                str(d.device_id): {"name": d.name, "zone": zones.of(d)}
                for d in cfg.devices
                if user.may_access_zone(zones.of(d))
            },
        }

    @app.put("/devices/{device_id}/zone")
    async def set_device_zone(
        device_id: int, body: ZoneRequest, user: User = Depends(require("manager"))
    ) -> dict[str, Any]:
        """Move a device to another zone -- what happens when a tenant relocates.

        Stored in the database rather than the config file so it takes effect
        immediately, without an edit and a restart.
        """
        device = _device(device_id)
        try:
            zones.set(device_id, body.zone, actor=user.username)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err

        # The cache carries the zone for display and for tenant filtering, so it
        # has to move too or the change is invisible until the next restart.
        state = cache.get(device_id)
        if state is not None:
            state.zone = body.zone
        return {"device_id": device_id, "zone": body.zone, "reconcile_required": True}

    # --- schedule groups --------------------------------------------------------

    @app.get("/groups")
    async def list_groups(user: User = Depends(require("manager"))) -> list[dict[str, Any]]:
        return [{**g, "summary": week_summary(g["week"])} for g in store.groups()]

    @app.post("/groups/seed-defaults", status_code=201)
    async def seed_groups(user: User = Depends(require("manager"))) -> dict[str, Any]:
        existing = {g["name"] for g in store.groups()}
        added = [
            store.add_group(spec["name"], spec["week"], spec["description"], actor="api")
            for spec in DEFAULT_GROUPS
            if spec["name"] not in existing
        ]
        return {"added": len(added), "skipped": len(DEFAULT_GROUPS) - len(added)}

    @app.post("/groups", status_code=201)
    async def create_group(body: GroupRequest,
                           user: User = Depends(require("manager"))) -> dict[str, Any]:
        """Create a schedule group.

        Until this existed the only way to get a group was seed-defaults, which
        adds a fixed list by name -- so a building needing a pattern the authors
        had not thought of had no route to it at all.
        """
        if any(g["name"].lower() == body.name.strip().lower() for g in store.groups()):
            raise HTTPException(409, f"a group named {body.name.strip()!r} already exists")

        week: dict[int, list[dict]] = {}
        for day in range(1, 8):
            given = body.week.get(day)
            if not given:
                # An omitted day is closed, written explicitly. A genuinely empty
                # daySchedule means Schedule_Default applies for the whole day,
                # which on a unit defaulting to Occupied is a suite conditioning
                # around the clock -- the opposite of what omitting a day reads as.
                week[day] = list(CLOSED_DAY)
                continue
            try:
                week[day] = validate_transitions(given)
            except ValueError as err:
                raise HTTPException(400, f"day {day}: {err}") from err

        group_id = store.add_group(body.name.strip(), week, body.description.strip(),
                                   actor=user.username)
        return {"group_id": group_id, "name": body.name.strip(),
                "summary": week_summary(week), "reconcile_required": True}

    @app.put("/groups/{group_id}/days/{day_of_week}")
    async def set_group_day(
        group_id: int, day_of_week: int, body: DayRequest,
        user: User = Depends(require("manager")),
    ) -> dict[str, Any]:
        if not 1 <= day_of_week <= 7:
            raise HTTPException(400, "day_of_week must be 1 (Mon) to 7 (Sun)")
        try:
            transitions = validate_transitions(body.transitions)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        store.set_group_day(group_id, day_of_week, transitions, actor="api")
        return {"group_id": group_id, "day": day_of_week, "transitions": transitions}

    @app.put("/devices/{device_id}/schedule-group/{group_id}")
    async def assign_group(device_id: int, group_id: int,
                           user: User = Depends(require("manager"))) -> dict[str, Any]:
        _device(device_id)
        store.assign_group(device_id, group_id, actor="api")
        return {"device_id": device_id, "group_id": group_id, "reconcile_required": True}

    @app.put("/zones/{zone}/schedule-group/{group_id}")
    async def assign_group_to_zone(
        zone: str, group_id: int, clear_day_overrides: bool = False,
        user: User = Depends(require("manager")),
    ) -> dict[str, Any]:
        """Put every device in a zone on one schedule group.

        A whole floor changes schedule as one event -- a tenant moves out, a floor
        goes dark -- and doing that a device at a time is both tedious and easy to
        leave half done. Six of floor 2's twelve suites had no group at all,
        which is how that looks when it goes wrong.

        Day overrides are the catch. They are resolved *over* the group, so a
        suite carrying one keeps opening on that day whatever group it is given:
        suite 205 had a Monday 05:45-19:00 override that would have reopened it on
        a Vacant schedule. They are reported always, and only cleared if asked.
        """
        if not store.group_week(group_id):
            raise HTTPException(404, f"no schedule group {group_id}")
        if zone in ("", "*"):
            raise HTTPException(400, "name a single zone")

        members = [d for d in cfg.devices if zones.of(d) == zone]
        if not members:
            raise HTTPException(
                404, f"no devices in zone {zone!r}; zones in use: "
                f"{', '.join(zones.known())}")

        assigned, overridden, cleared = [], [], []
        for device in members:
            store.assign_group(device.device_id, group_id, actor=user.username)
            assigned.append(device.device_id)
            for day in sorted(store.day_overrides(device.device_id)):
                if clear_day_overrides:
                    store.clear_day_override(device.device_id, day, actor=user.username)
                    cleared.append({"device_id": device.device_id, "day": day})
                else:
                    overridden.append({"device_id": device.device_id, "day": day})

        store.log(user.username, "zone.schedule_group", zone,
                  {"group_id": group_id, "devices": assigned,
                   "day_overrides_cleared": cleared,
                   "day_overrides_left": overridden})
        return {
            "zone": zone, "group_id": group_id, "devices": assigned,
            "day_overrides_cleared": cleared,
            # Named "still_open_on" because that is the consequence, not the
            # mechanism: these devices will ignore the group on these days.
            "still_open_on": overridden,
            "reconcile_required": True,
        }

    @app.put("/devices/{device_id}/schedule-override/{day_of_week}")
    async def set_override(device_id: int, day_of_week: int, body: DayRequest,
                           user: User = Depends(require("manager"))) -> dict[str, Any]:
        _device(device_id)
        if not 1 <= day_of_week <= 7:
            raise HTTPException(400, "day_of_week must be 1 (Mon) to 7 (Sun)")
        try:
            transitions = validate_transitions(body.transitions)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        store.set_day_override(device_id, day_of_week, transitions, actor="api")
        return {"device_id": device_id, "day": day_of_week, "reconcile_required": True}

    @app.delete("/devices/{device_id}/schedule-override/{day_of_week}")
    async def clear_override(device_id: int, day_of_week: int,
                             user: User = Depends(require("manager"))) -> dict[str, Any]:
        _device(device_id)
        if not store.clear_day_override(device_id, day_of_week, actor="api"):
            raise HTTPException(404, "no override for that day")
        return {"device_id": device_id, "day": day_of_week, "reconcile_required": True}

    @app.get("/devices/{device_id}/resolved-schedule")
    async def resolved_schedule(device_id: int,
                                user: User = Depends(current_user)) -> dict[str, Any]:
        """What this device *should* hold, before any reconcile."""
        device = require_device(device_id, user)
        group_id = store.group_for_device(device_id)
        if group_id is None:
            return {"device_id": device_id, "group_id": None,
                    "note": "no group assigned; device keeps its existing schedule"}
        overrides = store.day_overrides(device_id)
        week = resolve_week(store.group_week(group_id), overrides)
        return {
            "device_id": device_id,
            "group_id": group_id,
            "overridden_days": sorted(overrides),
            "summary": week_summary(week),
            "week": {DAYS[d - 1]: week[d] for d in range(1, 8)},
        }

    # --- dated one-off exceptions (manager) -------------------------------------

    @app.get("/exceptions")
    async def list_exceptions(upcoming_only: bool = False,
                              user: User = Depends(require("manager"))) -> list[dict[str, Any]]:
        return store.all_exceptions(upcoming_only=upcoming_only)

    @app.post("/exceptions", status_code=201)
    async def add_exception(body: ExceptionRequest,
                            user: User = Depends(require("manager"))) -> dict[str, Any]:
        try:
            transitions = validate_transitions(body.transitions)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        exception_id = store.add_exception(
            name=body.name, start_date=body.start_date, transitions=transitions,
            end_date=body.end_date, scope=body.scope, scope_ref=body.scope_ref, actor="api",
        )
        return {"id": exception_id, "reconcile_required": True}

    @app.delete("/exceptions/{exception_id}")
    async def delete_exception(exception_id: int,
                               user: User = Depends(require("manager"))) -> dict[str, Any]:
        if not store.delete_exception(exception_id, actor="api"):
            raise HTTPException(404, f"no exception {exception_id}")
        return {"deleted": exception_id, "reconcile_required": True}

    # --- user administration (admin only) ---------------------------------------

    @app.get("/users")
    async def list_users(user: User = Depends(require("admin"))) -> list[dict[str, Any]]:
        return auth.users()

    @app.post("/users", status_code=201)
    async def create_user(
        body: UserRequest, user: User = Depends(require("admin"))
    ) -> dict[str, Any]:
        # The password is generated here, never supplied by the caller. An admin
        # who types a password knows a credential belonging to someone else, and
        # people reuse passwords -- that cannot be un-known later. This is shown
        # once, in this response, and the account cannot do anything until its
        # owner replaces it.
        password = generate_password()
        try:
            granted = zones.validate_grant(body.zones) if body.role == "tenant" else []
            await asyncio.to_thread(
                auth.create_user, body.username, password, body.role,
                body.display_name, granted, user.username,
            )
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        except Exception as err:  # noqa: BLE001 - almost always a UNIQUE clash
            raise HTTPException(409, f"could not create user: {err}") from err
        return {
            "username": body.username,
            "role": body.role,
            "password": password,
            "must_change_password": True,
        }

    @app.put("/users/{username}/password")
    async def set_password(
        username: str, user: User = Depends(require("admin"))
    ) -> dict[str, Any]:
        """Reset someone's password to a fresh one-time value.

        Takes no body, for the same reason `POST /users` does not: an admin who
        chooses a password knows a credential belonging to someone else, and a
        human-chosen one may be weak or reused besides. `set_password` already
        marks it must-change when the actor is not the owner, so this closes the
        remaining half -- the *value* no longer comes from the caller either.
        """
        password = generate_password()
        try:
            if not await asyncio.to_thread(
                auth.set_password, username, password, user.username
            ):
                raise HTTPException(404, f"no user {username}")
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        return {
            "username": username,
            "password": password,
            "must_change_password": True,
            "sessions_revoked": True,
        }

    @app.put("/users/{username}/zones")
    async def set_zones(
        username: str, body: ZonesRequest, user: User = Depends(require("admin"))
    ) -> dict[str, Any]:
        try:
            cleaned = zones.validate_grant(body.zones)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        if not auth.set_zones(username, cleaned, actor=user.username):
            raise HTTPException(404, f"no user {username}")
        return {"username": username, "zones": cleaned}

    @app.delete("/users/{username}")
    async def deactivate_user(
        username: str, user: User = Depends(require("admin"))
    ) -> dict[str, Any]:
        if username == user.username:
            raise HTTPException(400, "cannot deactivate the account you are signed in as")
        if not auth.deactivate(username, actor=user.username):
            raise HTTPException(404, f"no user {username}")
        return {"username": username, "active": False}

    # Mounted last so it can close over require_device and the running services.
    app.include_router(
        build_ui_router(cfg, cache, store, auth, reconciler, client, zones, passkeys,
                        require_device, access_buttons)
    )

    return app
