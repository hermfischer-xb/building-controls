"""Browser-side WebAuthn, shared by the tenant page and the operator UI.

WebAuthn moves binary fields as ArrayBuffers, and JSON cannot carry those. Every
implementation therefore needs the same base64url conversions in both directions,
and getting one of them wrong produces an opaque `DOMException` with no
indication of which field was malformed. Written once here rather than twice.

The challenge is echoed back to the server as `_challenge` alongside the
credential. The server issued it, stored it, and deletes it on use -- sending it
back is how the server knows *which* pending challenge this response answers,
not a trust decision. A forged value simply matches no stored row.
"""

PASSKEY_JS = """
function b64urlToBytes(value) {
  const pad = '='.repeat((4 - value.length % 4) % 4);
  const raw = atob((value + pad).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}
function bytesToB64url(buffer) {
  const bytes = new Uint8Array(buffer);
  let s = '';
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
}

function passkeySupported() {
  return typeof PublicKeyCredential !== 'undefined' &&
         typeof navigator.credentials !== 'undefined' &&
         window.isSecureContext;
}

async function passkeyRegister(label) {
  const options = await api('POST', '/passkeys/register/options');
  const challenge = options.challenge;

  options.challenge = b64urlToBytes(options.challenge);
  options.user.id = b64urlToBytes(options.user.id);
  (options.excludeCredentials || []).forEach(c => { c.id = b64urlToBytes(c.id); });

  const cred = await navigator.credentials.create({ publicKey: options });
  return api('POST', '/passkeys/register', {
    label: label || 'phone',
    credential: {
      id: cred.id,
      rawId: bytesToB64url(cred.rawId),
      type: cred.type,
      _challenge: challenge,
      response: {
        clientDataJSON: bytesToB64url(cred.response.clientDataJSON),
        attestationObject: bytesToB64url(cred.response.attestationObject)
      }
    }
  });
}

// Prompts for Face ID / fingerprint and returns once the server has accepted the
// assertion. The verification is then good for a short window, so unlocking two
// doors in a row does not mean two face scans.
async function passkeyVerify() {
  const options = await api('POST', '/passkeys/verify/options');
  const challenge = options.challenge;

  options.challenge = b64urlToBytes(options.challenge);
  (options.allowCredentials || []).forEach(c => { c.id = b64urlToBytes(c.id); });

  let cred;
  try {
    cred = await navigator.credentials.get({ publicKey: options });
  } catch (err) {
    // Should not happen now that the action fires from a real gesture, but if
    // WebKit refuses again the person gets an instruction rather than a sentence
    // about document focus, which describes nothing they can see.
    if (/not focused|user gesture|user activation/i.test(err.message || '')) {
      const e = new Error('Tap the screen once, then hold the button again.');
      e.code = 'not_focused';
      throw e;
    }
    throw err;
  }
  return api('POST', '/passkeys/verify', {
    credential: {
      id: cred.id,
      rawId: bytesToB64url(cred.rawId),
      type: cred.type,
      _challenge: challenge,
      response: {
        clientDataJSON: bytesToB64url(cred.response.clientDataJSON),
        authenticatorData: bytesToB64url(cred.response.authenticatorData),
        signature: bytesToB64url(cred.response.signature),
        userHandle: cred.response.userHandle ? bytesToB64url(cred.response.userHandle) : null
      }
    }
  });
}

// Hold-to-open, for buttons that physically open something.
//
// A cold tap cannot open a door: the server refuses without a passkey assertion
// inside its verification window, and the Face ID prompt that follows is not
// something a pocket can pass. The gap is the window itself -- unlock the garage
// gate, put the phone away, walk to the entrance, and for those seconds a stray
// contact through fabric is a real unlock with nothing further to stop it. That
// is precisely when the phone is in a pocket, by design.
//
// So the door buttons want a deliberate hold rather than a tap. It costs the
// legitimate user nothing -- they are already pressing the button, they just keep
// pressing -- and a pocket produces brief, smearing contacts that do not hold
// still on one element for the better part of a second.
//
// Cancelled by movement as well as by release, since fabric drags across a screen
// rather than resting on it.
const HOLD_MS = 700;
// A thumb resting on glass is not still. The contact patch is wider than the
// reported point, and the point wanders as finger pressure changes -- over the
// better part of a second it drifts well past a dozen pixels without the person
// moving at all. Twelve px cancelled honest presses. Twenty-four is still far
// short of a deliberate drag across a 56px button, which is what this is for.
const HOLD_SLOP_PX = 24;
// Movement in the first moments is the press landing, not a smear. Sampling
// only after the finger has settled stops a hold from being cancelled by the
// act of starting it.
const HOLD_SETTLE_MS = 120;

// The hold arms the button; releasing it is what acts.
//
// Firing from inside the timer looks equivalent and is not. Opening a door ends
// in navigator.credentials.get(), and WebKit will only raise a Face ID sheet
// while the page holds user activation -- which a setTimeout callback does not.
// It refuses with "the document is not focused", a sentence that tells the
// person holding the phone nothing at all. A pointerup handler is a real
// gesture, so the sheet appears.
//
// Costs nothing in safety: the press must still survive HOLD_MS without
// drifting, and a pocket that manages that must then also let go.
function holdToAct(button, run, label) {
  let timer = null, start = null, fired = false, armed = false, downAt = 0, ended = null;
  const original = label || button.textContent;

  const reset = () => {
    if (timer) { clearTimeout(timer); timer = null; }
    start = null;
    armed = false;
    button.classList.remove('holding', 'armed');
    button.style.removeProperty('--hold');
    // Always, including after a press that acted. This used to skip the restore
    // once fired, on the theory that the action wanted to own the label -- but
    // reset() runs before run(), so all that skipping did was leave 'Release to
    // open' on screen for whatever came next to read. The dashboard's guard()
    // captures button.textContent as the label to put back when it finishes, so
    // it captured 'Release to open' and faithfully restored it: the button
    // stayed stuck on the hold prompt after every unlock, and after a cancelled
    // Face ID too. The tenant page never touched the label at all, so its doors
    // simply kept the prompt forever. Restoring here first means run() sees the
    // real legend.
    button.textContent = original;
  };

  button.addEventListener('pointerdown', (ev) => {
    if (button.disabled) return;
    fired = false;
    downAt = Date.now();
    start = {x: ev.clientX, y: ev.clientY};
    button.classList.add('holding');
    button.textContent = 'Hold…';
    // Keep receiving move/up even if the finger slides off the element.
    if (button.setPointerCapture) { try { button.setPointerCapture(ev.pointerId); } catch (e) {} }
    timer = setTimeout(() => {
      timer = null;
      armed = true;
      button.classList.add('armed');
      button.textContent = 'Release to open';
    }, HOLD_MS);
  });

  button.addEventListener('pointermove', (ev) => {
    if (!start) return;
    if (Date.now() - downAt < HOLD_SETTLE_MS) return;
    if (Math.hypot(ev.clientX - start.x, ev.clientY - start.y) > HOLD_SLOP_PX) {
      ended = 'drift';
      reset();
    }
  });

  // Not pointerleave. With the pointer captured above, the finger sliding past
  // the edge keeps sending events here and the slop check already judges it; a
  // leave that arrives anyway is a boundary artefact, and treating it as release
  // cancels a press that never ended.
  button.addEventListener('pointerup', (ev) => {
    ended = ev.type;
    if (!armed) { reset(); return; }
    // Still inside the gesture here, which is the whole point. reset() runs
    // first so the button is back to its own legend before the action starts;
    // an action that wants to say 'Working…' sets it from there and puts the
    // legend back when it is done.
    fired = true;
    reset();
    run();
  });
  button.addEventListener('pointercancel', (ev) => { ended = ev.type; reset(); });
  // A quick tap is not an error, it is someone who does not know yet -- and if
  // the hold was long enough to be a real attempt, saying what stopped it beats
  // repeating the same hint at someone who is already doing as they were told.
  button.addEventListener('click', (ev) => {
    ev.preventDefault();
    if (fired || typeof toast !== 'function') return;
    const held = Date.now() - downAt;
    toast(ended === 'drift' ? 'Keep still while holding'
        : ended === 'pointercancel' ? 'The phone cancelled that press — hold again'
        : held >= HOLD_MS ? 'That press did not register — hold again'
        : 'Hold the button, then let go', false);
  });
}

// Run an action that needs a verified person present. Verifies first if the
// server says so, then retries once -- so the common path is a single tap and
// the step-up only appears when it is actually needed.
async function withVerification(run) {
  try {
    return await run();
  } catch (err) {
    // Branch on the server's code. The message is prose meant for a person and
    // is free to change wording; matching against it made whether the door
    // opened depend on how politely the error was phrased.
    const needsVerify = err.code === 'verify_required'
      || /verify_required|verification required/i.test(err.message || '');
    if (!needsVerify) throw err;
    await passkeyVerify();
    return run();
  }
}
"""
