#!/usr/bin/env python3
"""Parse the JavaScript every page emits, and check the HTML is well-formed.

Exists because of a bug that shipped: a `\\n` written into a non-raw Python
f-string became a real newline inside a single-quoted JS string, so the browser
hit `SyntaxError: Invalid or unexpected token`. Each page carries **one** inline
`<script>` block holding all of its functions, so a parse error anywhere kills
every control on the page -- create, deactivate, edit zones -- and it fails in
the browser, with nothing in the server log.

`tools/test_passwords.py` passed 24 of 24 against that page. It drives the API
end to end and never looks at the rendered JavaScript, so no amount of coverage
there can see this class of fault. Hence this: render every page, extract every
script, and hand it to `node --check`.

    .venv/bin/python tools/test_pages.py

Skips the JavaScript checks with a warning if node is missing; the HTML checks
still run.
"""

from __future__ import annotations

import html.parser
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from bms.auth import User  # noqa: E402
from bms.tenant_page import render as render_tenant  # noqa: E402
from bms.ui import pages  # noqa: E402

SCRIPT_RE = re.compile(r"<script[^>]*>(.*?)</script>", re.S)

ADMIN = User(1, "herm", "Herm", "admin", ())
TENANT = User(2, "suite301", "Copperfield CPA", "tenant", ("floor-3",))
FIRST_LOGIN = User(3, "suite305", "Bright Dental", "tenant", ("floor-3",),
                   must_change_password=True)

DEVICE = {
    "device_id": 326, "name": "Suite 326", "zone": "floor-3",
    "address": "192.168.10.226", "online": True, "unstable": False, "stale": False,
    "age_seconds": 4.0, "consecutive_failures": 0, "last_poll_ms": 640,
    "avg_poll_ms": 655, "failure_rate": 0.0, "total_polls": 120, "total_failures": 0,
    "values": {"space_temp": 73.4, "effective_heat_sp": 68, "effective_cool_sp": 76,
               "effective_occupancy": 1, "active_cool_stages": 1, "fan_running": True},
}
ACCOUNTS = [
    {"username": "herm", "display_name": "Herm", "role": "admin", "active": True,
     "zones": [], "last_login": 1754300000.0, "must_change_password": False},
    {"username": "suite301", "display_name": "Copperfield CPA", "role": "tenant",
     "active": True, "zones": ["floor-3"], "last_login": None,
     "must_change_password": True},
]
RECONCILE = {
    "last_run": 1754300000.0, "age_seconds": 12.0,
    "devices": [{"name": "Suite 326", "ok": True, "changed": [], "errors": []}],
    "clock_drift_seconds": {"326": 1.5},
}

# Names that would otherwise sail through: quotes, angle brackets, a backslash
# and an apostrophe are exactly what breaks either HTML attributes or a JS
# string literal, and tenant and device names are operator-supplied free text.
HOSTILE = "O'Brien & <Sons> \"Ltd\" \\ 100%"

PAGES = [
    ("dashboard", lambda: pages.dashboard(
        ADMIN, [DEVICE], RECONCILE, {"temperature_f": 88.0, "humidity_pct": 30.0,
                                     "source": "open-meteo"},
        doors=[{"id": 18, "name": HOSTILE}],
        lighting=[{"id": 6, "name": "Floor 3", "duration": "10 minutes", "hold": False},
                  {"id": 12, "name": "Maintenance", "duration": "6 hours", "hold": True}])),
    ("dashboard (tenant, no devices)", lambda: pages.dashboard(TENANT, [], None)),
    ("device_detail", lambda: pages.device_detail(
        ADMIN, {**DEVICE, "name": HOSTILE}, [{"id": 1, "name": HOSTILE}], 1, {},
        {"monday": [{"time": "06:00", "state": 0}]}, known_zones=["floor-3"])),
    ("password_page", lambda: pages.password_page(FIRST_LOGIN)),
    ("password_page (voluntary)", lambda: pages.password_page(ADMIN)),
    ("security_page", lambda: pages.security_page(
        TENANT, [{"credential_id": "abc", "label": HOSTILE,
                  "created_at": 1754300000.0, "last_used_at": None}], True)),
    ("security_page (unavailable)", lambda: pages.security_page(
        TENANT, [], False, "requires https")),
    ("users", lambda: pages.users(ADMIN, ACCOUNTS, ["floor-3", "floor-2"])),
    ("zones_page", lambda: pages.zones_page(
        ADMIN, [{"device_id": 326, "name": HOSTILE, "address": "1.2.3.4",
                 "zone": "floor-3"}], ["floor-3"],
        [{"username": "suite301", "display_name": HOSTILE, "zones": ["floor-3"]}])),
    ("schedules", lambda: pages.schedules(
        ADMIN, [{"id": 1, "name": HOSTILE, "description": "Mon-Fri",
                 "week": {d: [] for d in range(1, 8)}}],
        # A device on no group at all, which is the state six of floor 2's suites
        # were found in, plus a hostile zone name reaching the zone pickers.
        [{"name": "Suite 326", "group_id": 1}, {"name": HOSTILE, "group_id": None}],
        known_zones=[HOSTILE, "floor-2"],
        zone_members={HOSTILE: ["Suite 326"], "floor-2": ["Suite 201", "Suite 205"]},
        # A zone on one group, and a zone whose devices disagree -- the picker has
        # to be able to say "mixed" rather than pick one and look authoritative.
        zone_groups={HOSTILE: [1], "floor-2": [1, None]})),
    ("holidays", lambda: pages.holidays(
        ADMIN, [{"id": 1, "name": HOSTILE, "rule_type": "fixed", "month": 7, "day": 4,
                 "year": None, "end_month": None, "end_day": None,
                 "week_of_month": None, "day_of_week": None, "state": 1,
                 "scope": "global", "scope_ref": "*", "enabled": True,
                 "dates": ["2026-07-04"]}],
        [], 2026, known_zones=["floor-3"],
        devices=[{"device_id": 326, "name": "Suite 326"}])),
    ("tenant page", lambda: render_tenant(
        326, "Suite 326", {"space_temp": 73.4}, passkeys_available=True,
        has_passkey=True, doors=[{"id": 18, "name": HOSTILE}],
        lighting=[{"id": 6, "duration": "10 minutes", "hold": False},
                  {"id": 12, "duration": "6 hours", "hold": True}])),
    ("system", lambda: pages.system(
        ADMIN, {"devices_total": 16, "devices_online": 15, "poll_interval_seconds": 30},
        RECONCILE,
        [{"ts": 1754300000.0, "actor": "herm", "action": "door.unlock",
          "target": HOSTILE, "outcome": "ok"}],
        links=[DEVICE])),
]


class WellFormed(html.parser.HTMLParser):
    """Catches tags left unclosed by an f-string branch that emitted nothing."""

    VOID = {"meta", "link", "br", "hr", "img", "input", "source", "col"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.problems: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack:
            self.problems.append(f"</{tag}> with nothing open")
        elif self.stack[-1] != tag:
            self.problems.append(f"</{tag}> closes <{self.stack[-1]}>")
            if tag in self.stack:
                while self.stack and self.stack.pop() != tag:
                    pass
        else:
            self.stack.pop()


results: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    results.append((ok, label))
    print(f"  {'ok  ' if ok else 'FAIL'} {label}")
    if not ok and detail:
        print("\n".join(f"         {line}" for line in detail.strip().splitlines()[:8]))


def check_scripts(name: str, html_text: str, node: str | None) -> None:
    scripts = SCRIPT_RE.findall(html_text)
    if not scripts:
        return
    if node is None:
        return
    for i, source in enumerate(scripts):
        if not source.strip():
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(source)
            path = fh.name
        proc = subprocess.run([node, "--check", path], capture_output=True, text=True)
        pathlib.Path(path).unlink()
        label = f"{name}: script {i + 1} of {len(scripts)} parses"
        check(proc.returncode == 0, label, proc.stderr)


WIRING_HARNESS = """
// Each <script> in a page is compiled separately but shares one global, so a
// helper defined in a later block does not exist when an earlier block *runs*.
// vm reproduces exactly that; concatenating the sources would not, and would
// have declared this page healthy.
const vm = require('vm');
const scripts = SCRIPTS_JSON;

const el = () => ({
  addEventListener(){}, removeEventListener(){}, setPointerCapture(){},
  classList:{add(){}, remove(){}, contains(){ return false; }, toggle(){}},
  style:{removeProperty(){}, setProperty(){}}, dataset:{door:'1', light:'1', id:'1'},
  textContent:'', innerHTML:'', value:'', disabled:false, checked:false,
  querySelector(){ return el(); }, querySelectorAll(){ return []; },
  appendChild(){}, remove(){}, focus(){}, closest(){ return null; },
  getAttribute(){ return null; }, setAttribute(){}
});
// Timers are inert on purpose. Only top-level execution is under test, and a
// page that starts a refresh interval would otherwise keep node alive forever.
const noTimer = () => 0;
const sandbox = {
  console, require, JSON, Math,
  setTimeout: noTimer, clearTimeout: noTimer,
  setInterval: noTimer, clearInterval: noTimer,
  document: {
    querySelectorAll: () => [el(), el()], querySelector: () => el(),
    getElementById: () => el(), createElement: () => el(),
    addEventListener(){}, body: el(), documentElement: el(), cookie: ''
  },
  window: {
    addEventListener(){}, location:{pathname:'/', href:'/', reload(){}},
    matchMedia: () => ({matches:false, addEventListener(){}, addListener(){}}),
    localStorage:{getItem(){ return null; }, setItem(){}, removeItem(){}}
  },
  navigator: {credentials:{}}, location:{pathname:'/', href:'/', reload(){}},
  localStorage:{getItem(){ return null; }, setItem(){}, removeItem(){}},
  fetch: async () => ({ok:true, status:200, json: async () => ({})}),
  btoa: s => Buffer.from(s, 'binary').toString('base64'),
  atob: s => Buffer.from(s, 'base64').toString('binary'),
  PublicKeyCredential: function(){}, Uint8Array, Buffer, Date, Error, Promise
};
sandbox.window.document = sandbox.document;
vm.createContext(sandbox);

const errors = [];
scripts.forEach((src, i) => {
  try { vm.runInContext(src, sandbox, {filename: 'script' + i + '.js'}); }
  catch (err) { errors.push({index: i, name: err.name, message: err.message}); }
});
console.log(JSON.stringify(errors));
// Nothing here should outlive the run; leave nothing for node to wait on.
process.exit(0);
"""


def check_wiring_runs(name: str, html_text: str, node: str | None) -> None:
    """The page's own scripts must survive being *run*, not merely parsed.

    `node --check` proved every block was syntactically valid while the dashboard
    was completely dead: the access card calls `holdToAct(...)` as it wires the
    buttons, and the block defining it was emitted after `<main>`. The call threw
    ReferenceError, the rest of that block never ran, and so no door and no light
    was wired to anything. It parsed perfectly. It rendered perfectly. Every
    button was inert, and the only visible symptom was a focus ring.

    A helper named inside a handler survives either order, because it resolves
    when the handler fires. That is why this hid for so long -- it takes a helper
    needed at parse time to expose it, and then it takes down the whole block.
    """
    if node is None:
        return
    scripts = [s for s in SCRIPT_RE.findall(html_text) if s.strip()]
    if not scripts:
        return
    source = WIRING_HARNESS.replace("SCRIPTS_JSON", json.dumps(scripts))
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "wiring.js"
        path.write_text(source)
        proc = subprocess.run([node, str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        check(False, f"{name}: scripts run", proc.stderr.strip()[:400])
        return
    errors = json.loads(proc.stdout.strip().splitlines()[-1])
    # Only undefined identifiers are judged. A stub DOM cannot satisfy every page,
    # and failing on a TypeError from a missing stub property would make this
    # test about the harness rather than about the page.
    missing = [f"script {e['index'] + 1}: {e['message']}"
               for e in errors if e["name"] == "ReferenceError"]
    check(not missing, f"{name}: every helper a script calls is already defined",
          "\n".join(missing))


def check_doors_are_held(name: str, html_text: str) -> None:
    """A door button must be hold-to-open, never a plain click.

    The server already refuses an unlock without a passkey assertion inside its
    verification window, so a cold tap cannot open anything. The gap is the
    window itself: it exists so that unlocking a gate, pocketing the phone and
    walking to the entrance does not demand a second face scan -- which is
    precisely the interval during which the phone is in a pocket. A hold is what
    keeps a stray contact through fabric from being an unlock.

    Asserted here because it is invisible from the outside: a door wired back to
    `addEventListener('click', ...)` looks identical, works when tested by hand,
    and quietly reopens the hole.
    """
    if 'class="door"' not in html_text:
        return
    check("holdToAct(b" in html_text, f"{name}: door buttons are hold-to-open")
    check("'.door').forEach(b => b.addEventListener('click'" not in html_text,
          f"{name}: no door wired to a plain click")

    # Lighting splits by cost rather than being all one or the other. Six hours of
    # building-wide light is as expensive to fire by accident as a door; ten
    # minutes of corridor light is not, and making that hold too would train
    # people to hold everything.
    if 'class="light' in html_text:
        check('class="light hold"' in html_text,
              f"{name}: a long lighting action is hold-gated")
        check('class="light"' in html_text,
              f"{name}: a short lighting action stays a plain tap")


def main() -> int:
    node = shutil.which("node")
    if node is None:
        print("node not found -- JavaScript is NOT being checked. "
              "`brew install node` to enable it.\n", file=sys.stderr)

    for name, render in PAGES:
        try:
            html_text = render()
        except Exception as err:  # noqa: BLE001 - a page that raises is the finding
            check(False, f"{name}: renders", f"{type(err).__name__}: {err}")
            continue
        check(True, f"{name}: renders")

        parser = WellFormed()
        parser.feed(html_text)
        check(not parser.problems, f"{name}: HTML is balanced",
              "\n".join(parser.problems))

        # The hostile name must survive as escaped text, never as raw markup.
        if HOSTILE in html_text:
            check(False, f"{name}: escapes operator-supplied names",
                  "an unescaped name reached the page")

        check_doors_are_held(name, html_text)
        check_scripts(name, html_text, node)
        check_wiring_runs(name, html_text, node)

    failures = sum(1 for ok, _ in results if not ok)
    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'} "
          f"({len(results)} checks)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
