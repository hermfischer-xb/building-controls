#!/usr/bin/env python3
"""The Face ID step-up actually runs when the server asks for it.

This covers a fault that every other check in this repo was blind to. The server
was right, the page rendered, the JavaScript parsed, and the door still did not
open: `api()` threw an Error carrying only the *sentence* "Confirm with Face ID
or your fingerprint.", while `withVerification()` decided whether to prompt by
regex-matching that sentence for "verify_required". The wording never contained
the code, so the assertion was never started -- the toast told the user to
confirm with Face ID and nothing ever asked them to.

The tenant page happened to work, because its helper surfaced the code as the
message instead. Two helpers, two different contracts, one of them silently
wrong, and the only visible symptom was a door that would not open for one
account and did for another.

So this asserts the contract rather than the wording:

    the server emits `code: verify_required`
      -> the client helper puts it on `err.code`
      -> withVerification prompts, then retries the original action

Runs the real JavaScript in node -- `bms.ui.layout.JS` and
`bms.passkey_js.PASSKEY_JS`, imported, not retyped. Skips with a warning if node
is missing, like tools/test_pages.py.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Relative to this file, like every other tool here. An absolute path works
# on the machine it was written on and nowhere else -- including CI, the
# other developer machine, and any checkout not at that exact location.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from bms.passkey_js import PASSKEY_JS  # noqa: E402
from bms.ui.layout import JS  # noqa: E402

failures: list[str] = []


def check(ok: bool, label: str) -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}")
    if not ok:
        failures.append(label)


# The body FastAPI actually sends for HTTPException(401, {...}): the detail dict
# nested under "detail".
VERIFY_401 = {
    "detail": {
        "error": "verification required",
        "code": "verify_required",
        "detail": "Confirm with Face ID or your fingerprint.",
    }
}
PANEL_503 = {"detail": "could not reach the door controller: timeout"}

HARNESS = """
// --- stubs -----------------------------------------------------------------
let unlockCalls = 0, verifyOptionsCalls = 0, verifyCalls = 0, credentialsGet = 0;
const scenario = SCENARIO;

global.fetch = async (path, opts) => {
  const reply = (status, body) => ({
    ok: status < 400, status,
    json: async () => body
  });
  if (path === '/passkeys/verify/options') {
    verifyOptionsCalls++;
    return reply(200, {challenge: 'AAAA', allowCredentials: [{id: 'BBBB'}]});
  }
  if (path === '/passkeys/verify') { verifyCalls++; return reply(200, {verified: true}); }
  if (path.endsWith('/unlock')) {
    unlockCalls++;
    // First attempt fails the way the scenario says; a later one succeeds,
    // which is what proves the retry happened rather than being swallowed.
    if (unlockCalls === 1) return reply(scenario.status, scenario.body);
    return reply(200, {door: 'Front', unlocked: true, lights: 1});
  }
  throw new Error('unexpected fetch: ' + path);
};

// defineProperty, not assignment. Node 21 and later ship a real `navigator`
// global defined as a getter with no setter, so `global.navigator = {...}`
// silently does nothing there -- the stub never takes, credentials is undefined,
// and the step-up appears broken on a newer Node while passing on an older one.
// A test whose verdict depends on the runtime's version is worse than no test.
//
// `global` rather than `globalThis` because in Node they are the same object and
// `global` has been there since long before either. That distinction mattered
// literally: the gateway machine ran Node 10 until this was written, where
// globalThis is a ReferenceError that takes the harness down before a single
// check runs. Both machines are current now, so nothing here depends on it any
// more -- but the harness should not be the thing that decides which runtimes
// this repo can be tested on.
Object.defineProperty(global, 'navigator', {
  configurable: true,
  value: {credentials: {get: async () => {
    credentialsGet++;
    return {
      id: 'CCCC', type: 'public-key', rawId: new Uint8Array([1, 2, 3]),
      response: {
        clientDataJSON: new Uint8Array([1]), authenticatorData: new Uint8Array([2]),
        signature: new Uint8Array([3]), userHandle: null
      }
    };
  }}}
});
global.btoa = s => Buffer.from(s, 'binary').toString('base64');
global.atob = s => Buffer.from(s, 'base64').toString('binary');

// --- the real code under test ----------------------------------------------
LAYOUT_JS
PASSKEY_JS

// --- the action the door button performs ------------------------------------
(async () => {
  let result = null, error = null;
  try {
    result = await withVerification(() => api('POST', '/doors/53/unlock'));
  } catch (err) {
    error = {message: err.message, code: err.code || null, status: err.status || null};
  }
  console.log(JSON.stringify({
    unlockCalls, verifyOptionsCalls, verifyCalls, credentialsGet, result, error
  }));
})();
"""


HOLD_HARNESS = """
// A button that records what was wired to it and can be driven like a finger.
function makeButton() {
  const listeners = {};
  return {
    textContent: 'Front door', disabled: false,
    classList: {
      _s: {},
      add(...c) { c.forEach(x => { this._s[x] = true; }); },
      remove(...c) { c.forEach(x => { delete this._s[x]; }); },
      contains(c) { return !!this._s[c]; }
    },
    style: {removeProperty(){}, setProperty(){}},
    setPointerCapture() {},
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    dispatch(name, ev) {
      (listeners[name] || []).forEach(fn => fn(Object.assign(
        {type: name, preventDefault(){}, clientX: 0, clientY: 0, pointerId: 1}, ev || {})));
    }
  };
}
const sleep = ms => new Promise(r => setTimeout(r, ms));

PASSKEY_JS

(async () => {
  const out = {};

  // A full press: down, wait past the threshold, release.
  {
    const b = makeButton();
    let firedDuring = null;
    holdToAct(b, () => { firedDuring = phase; });
    var phase = 'holding';
    b.dispatch('pointerdown');
    await sleep(HOLD_MS + 150);
    out.firedFromTimer = firedDuring;          // must stay null
    out.armedLabel = b.textContent;            // must invite a release
    phase = 'pointerup';
    b.dispatch('pointerup');
    out.firedFromRelease = firedDuring;        // must be 'pointerup'
    out.labelAfterRelease = b.textContent;     // must be the legend again
  }

  // A press that acts, wrapped the way the dashboard wraps it: the action puts
  // its own word on the button and restores whatever it found there. If the
  // hold prompt is still on the button when the action starts, the action saves
  // it and puts *it* back -- which is how 'Release to open' got stuck on the
  // button after every successful unlock, and after a cancelled Face ID too.
  {
    const b = makeButton();
    holdToAct(b, async () => {
      const label = b.textContent;
      b.textContent = 'Working…';
      await sleep(20);
      b.textContent = label;
    });
    b.dispatch('pointerdown');
    await sleep(HOLD_MS + 150);
    b.dispatch('pointerup');
    out.labelDuringAction = b.textContent;     // the action's own word
    await sleep(120);
    out.labelAfterAction = b.textContent;      // must be the legend again
  }

  // Released too early: nothing happens.
  {
    const b = makeButton();
    let ran = 0;
    holdToAct(b, () => { ran++; });
    b.dispatch('pointerdown');
    await sleep(HOLD_MS / 3);
    b.dispatch('pointerup');
    await sleep(HOLD_MS);
    out.shortPressRan = ran;
  }

  // Dragged across the button, the way fabric does: nothing happens.
  {
    const b = makeButton();
    let ran = 0;
    holdToAct(b, () => { ran++; });
    b.dispatch('pointerdown');
    await sleep(200);
    b.dispatch('pointermove', {clientX: 200, clientY: 0});
    await sleep(HOLD_MS);
    b.dispatch('pointerup');
    out.smearRan = ran;
  }

  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


def run_hold(node: str) -> dict:
    source = HOLD_HARNESS.replace("PASSKEY_JS", PASSKEY_JS)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hold.js"
        path.write_text(source)
        proc = subprocess.run([node, str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"hold harness failed to run:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def run(node: str, scenario: dict) -> dict:
    source = (HARNESS
              .replace("SCENARIO", json.dumps(scenario))
              .replace("LAYOUT_JS", JS)
              .replace("PASSKEY_JS", PASSKEY_JS))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "harness.js"
        path.write_text(source)
        proc = subprocess.run([node, str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"harness failed to run:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def main() -> int:
    node = shutil.which("node")
    if node is None:
        print("node not found -- skipping (install node to run this)")
        return 0

    print("--- the server still emits the code the client branches on ---")
    api_src = Path("bms/api.py").read_text()
    codes = set(re.findall(r'"code":\s*"([a-z_]+)"', api_src))
    check("verify_required" in codes,
          'api.py raises {"code": "verify_required"} -- renaming it silently '
          "disarms the step-up")

    print("\n--- a 401 asking for verification prompts, then retries ---")
    got = run(node, {"status": 401, "body": VERIFY_401})
    check(got["verifyOptionsCalls"] == 1, "the assertion was started")
    check(got["credentialsGet"] == 1, "Face ID / fingerprint was actually asked for")
    check(got["verifyCalls"] == 1, "the assertion was sent back to the server")
    check(got["unlockCalls"] == 2, "the unlock was retried after verifying")
    check(got["error"] is None, "no error reached the user")
    check(bool(got["result"] and got["result"].get("unlocked")), "the door opened")

    # Firing from the hold timer instead looks identical and is not: WebKit
    # raises a Face ID sheet only while the page holds user activation, which a
    # setTimeout callback does not have. It refused with "the document is not
    # focused" and the door stayed shut. Nothing about the source says this, so
    # it is exactly the kind of thing a later tidy-up puts back.
    print("\n--- the door acts on release, inside the gesture ---")
    hold = run_hold(node)
    check(hold["firedFromTimer"] is None,
          "the hold timer arms the button and does NOT act on its own")
    check("elease" in hold["armedLabel"],
          f"and says so -- the button reads {hold['armedLabel']!r}")
    check(hold["firedFromRelease"] == "pointerup",
          "the unlock runs inside the pointerup handler, where Face ID is allowed")
    check(hold["labelAfterRelease"] == "Front door",
          "the button goes back to its legend once the press acts")
    check(hold["labelDuringAction"] == "Working…",
          "an action that renames the button still wins while it runs")
    check(hold["labelAfterAction"] == "Front door",
          "and the legend it restores afterwards is the real one, not the hold "
          "prompt")
    check(hold["shortPressRan"] == 0, "a press released too early opens nothing")
    check(hold["smearRan"] == 0, "a press dragged across the button opens nothing")

    print("\n--- the error carries the code, not just prose ---")
    got = run(node, {"status": 503, "body": PANEL_503})
    check(got["error"] is not None, "an unrelated failure still propagates")
    check(got["verifyOptionsCalls"] == 0,
          "and does NOT prompt for Face ID -- only verify_required does")
    check(got["unlockCalls"] == 1, "and is not retried")
    check("door controller" in (got["error"] or {}).get("message", ""),
          "the message a person reads is the server's sentence")
    check((got["error"] or {}).get("status") == 503, "the status is on the error")

    print()
    if failures:
        print(f"FAILED: {len(failures)}")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
