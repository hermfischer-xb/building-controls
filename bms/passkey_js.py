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

  const cred = await navigator.credentials.get({ publicKey: options });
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
const HOLD_SLOP_PX = 12;

function holdToAct(button, run, label) {
  let timer = null, start = null, fired = false;
  const original = label || button.textContent;

  const reset = () => {
    if (timer) { clearTimeout(timer); timer = null; }
    start = null;
    button.classList.remove('holding');
    button.style.removeProperty('--hold');
    if (!fired) button.textContent = original;
  };

  button.addEventListener('pointerdown', (ev) => {
    if (button.disabled) return;
    fired = false;
    start = {x: ev.clientX, y: ev.clientY};
    button.classList.add('holding');
    button.textContent = 'Hold…';
    // Keep receiving move/up even if the finger slides off the element.
    if (button.setPointerCapture) { try { button.setPointerCapture(ev.pointerId); } catch (e) {} }
    timer = setTimeout(() => {
      fired = true;
      reset();
      run();
    }, HOLD_MS);
  });

  button.addEventListener('pointermove', (ev) => {
    if (!start) return;
    if (Math.hypot(ev.clientX - start.x, ev.clientY - start.y) > HOLD_SLOP_PX) reset();
  });

  for (const name of ['pointerup', 'pointercancel', 'pointerleave']) {
    button.addEventListener(name, reset);
  }
  // A quick tap is not an error, it is someone who does not know yet.
  button.addEventListener('click', (ev) => {
    ev.preventDefault();
    if (!fired && typeof toast === 'function') toast('Hold the button to open', false);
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
