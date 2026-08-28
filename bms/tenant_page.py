"""The tenant-facing bypass page.

Designed for a phone held one-handed, not a desktop. Someone using this is
standing in a car park on a hot Saturday deciding to go into the office; the whole
interaction should be one tap and a glance at the result.

Consequences of that:

* Buttons are large fixed durations, not a number entry or a slider. Nobody wants
  to type "180" on a phone.
* Current state is stated in words ("Cooling now, 2h 47m left"), not as a
  dashboard of point values.
* No build step, no framework, no external assets -- it has to load instantly over
  a phone connection and keep working when the office wifi is flaky.

The bypass timer is what makes this safe to expose to tenants without an approval
workflow: it expires on the device by itself, so the worst case of a stray tap is
a few hours of conditioning, not a floor left running all weekend.
"""

from __future__ import annotations

from html import escape

from .passkey_js import PASSKEY_JS


def e(value) -> str:
    """Escape for HTML.

    The operator UI has always done this and this page never did. Door names come
    from `config/devices.yaml`, suite names from the same, and the lighting
    duration text straight off the access panel -- none of it typed by a tenant,
    but all of it free text that an ampersand is enough to break. A door called
    "Smith & Sons" rendered invalid markup, and the page that opens doors is a
    poor place to be relaxed about it.
    """
    return escape("" if value is None else str(value), quote=True)
from .ui.layout import FAVICON

# Offered durations. Kept short and legible; the device caps at 1080 minutes but
# a tenant popping in on a weekend does not need an 18-hour option.
DURATIONS = ((60, "1 hour"), (120, "2 hours"), (180, "3 hours"), (240, "4 hours"))


def render_login(error: str = "", next_url: str = "/") -> str:
    """Login form, styled to match the tenant page since that is where it appears."""
    message = f'<p id="msg" class="err" style="display:block">{error}</p>' if error else ""
    return f"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex, nofollow, noarchive, nosnippet">
<title>Sign in</title>
<link rel="icon" href="{FAVICON}">
<style>
 *{{box-sizing:border-box}}
 body{{font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
      margin:0;padding:env(safe-area-inset-top) max(1.25rem,env(safe-area-inset-right))
            max(2rem,env(safe-area-inset-bottom)) max(1.25rem,env(safe-area-inset-left));max-width:26rem;
      margin-inline:auto;background:#fff;color:#111}}
 h1{{font-size:1.35rem;margin:2rem 0 1.5rem}}
 label{{display:block;font-size:.9rem;color:#555;margin:0 0 .35rem}}
 input{{font:inherit;width:100%;padding:.9rem 1rem;border:1px solid #d0d0d5;
        border-radius:12px;margin-bottom:1rem;background:#fff;color:#111}}
 button{{font:inherit;font-weight:600;width:100%;padding:1.1rem;border:0;
         border-radius:14px;background:#1a73e8;color:#fff;min-height:56px}}
 #msg{{padding:.85rem 1rem;border-radius:12px;font-size:.95rem;display:none}}
 #msg.err{{background:#fce8e6;color:#c5221f}}
 @media(prefers-color-scheme:dark){{
   body{{background:#0d0d0f;color:#f2f2f4}} label{{color:#9a9aa2}}
   input{{background:#1c1c20;border-color:#3a3a42;color:#f2f2f4}}
   #msg.err{{background:#2d1614;color:#f28b82}}
 }}
</style>
<h1>Sign in</h1>
{message}
<form method="post" action="/login">
  <input type="hidden" name="next" value="{next_url}">
  <label for="u">Username</label>
  <input id="u" name="username" autocomplete="username" autocapitalize="none"
         autocorrect="off" required autofocus>
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
"""


def render(device_id: int, name: str, state: dict,
           passkeys_available: bool = False, has_passkey: bool = False,
           doors: list[dict] | None = None,
           lighting: list[dict] | None = None) -> str:
    values = state.get("values", {})
    online = state.get("online", False)
    stale = state.get("stale", True)

    temp = values.get("space_temp")
    remaining = values.get("bypass_remaining_minutes")
    active = bool(values.get("bypass_active"))
    occupancy = values.get("effective_occupancy")

    temp_text = f"{temp:.0f}°F" if isinstance(temp, (int, float)) else "—"

    if not online or stale:
        status_class, status = "warn", "Can't reach the thermostat right now"
    elif active and isinstance(remaining, (int, float)) and remaining > 0:
        # no_BypassRemTime reports the configured bypass period and was not
        # observed decrementing minute by minute, so this is stated as the
        # period rather than a live countdown. Claiming "2h 47m left" from a
        # value that does not tick would be a lie the tenant could catch.
        hours, minutes = divmod(int(remaining), 60)
        period = f"{hours}h {minutes:02d}m" if hours else f"{minutes} min"
        status_class, status = "on", f"Running now — about {period}"
    elif occupancy == 1:  # OccupancyState.OCCUPIED
        status_class, status = "on", "Already occupied on the normal schedule"
    else:
        status_class, status = "off", "Currently unoccupied"

    buttons = "".join(
        f'<button type="button" data-minutes="{minutes}">{label}</button>'
        for minutes, label in DURATIONS
    )

    # Doors and lights. Each is momentary or self-expiring on the panel, which is
    # what makes them safe to put on a page a tenant reaches from a bookmark --
    # nothing here can be left switched on indefinitely. The one case that is not
    # self-expiring is bounded by the panel instead: when the guard answers with a
    # steady on (see _lighting_plan), the corridor's own lighting schedule
    # switches it off that evening.
    door_section = ""
    if doors:
        door_buttons = "".join(
            f'<button type="button" class="door" data-door="{int(d["id"])}">'
            f'{e(d["name"])}</button>'
            for d in doors
        )
        door_section = (
            '<h2>Open a door</h2>'
            f'<div class="grid">{door_buttons}</div>'
            '<p class="hint"><b>Press and hold, then let go</b> — a quick tap '
            'will not, so the phone in your pocket cannot open a door by accident. '
            'Unlocks for a few seconds, then locks itself. Your floor lights '
            'come on too.</p>'
        )

    light_section = ""
    if lighting:
        light_buttons = "".join(
            f'<button type="button" class="light{" hold" if t.get("hold") else ""}" '
            f'data-light="{int(t["id"])}">'
            f'{e(t["duration"] or "Lights on")}</button>'
            for t in lighting
        )
        light_section = (
            '<h2>Hallway lights</h2>'
            f'<div class="grid">{light_buttons}</div>'
        )

    # Enrolment lives on the operator UI, which a tenant has no other route to.
    # Without a link from here the feature is unreachable for the people it is
    # for -- and door unlock refuses until a device is registered, so the prompt
    # has to appear before they ever meet that refusal.
    if not passkeys_available:
        footer = ""
    elif has_passkey:
        footer = ('<p class="foot"><a href="/ui/security">Manage your devices</a></p>')
    else:
        footer = (
            '<p class="foot"><a href="/ui/security">Set up Face ID</a>'
            ' — needed before you can open a door remotely.</p>'
        )

    return f"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex, nofollow, noarchive, nosnippet">
<meta name="theme-color" content="#111">
<title>{e(name)} — comfort</title>
<link rel="icon" href="{FAVICON}">
<style>
 *{{box-sizing:border-box}}
 body{{font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
      margin:0;padding:env(safe-area-inset-top) max(1.25rem,env(safe-area-inset-right))
            max(2rem,env(safe-area-inset-bottom)) max(1.25rem,env(safe-area-inset-left));max-width:30rem;
      margin-inline:auto;background:#fff;color:#111}}
 h1{{font-size:1.35rem;margin:1.5rem 0 .25rem}}
 .sub{{color:#666;margin:0 0 1.5rem}}
 .card{{border-radius:16px;padding:1.25rem;margin-bottom:1.5rem;background:#f4f4f5}}
 .temp{{font-size:3rem;font-weight:600;line-height:1;margin:0}}
 .status{{margin:.75rem 0 0;font-weight:500}}
 .on .status{{color:#137333}} .off .status{{color:#666}} .warn .status{{color:#c5221f}}
 h2{{font-size:1rem;margin:0 0 .75rem;color:#444}}
 .grid{{display:grid;grid-template-columns:1fr 1fr;gap:.75rem}}
 button{{font:inherit;font-weight:600;padding:1.1rem .5rem;border-radius:14px;
         border:1px solid #d0d0d5;background:#fff;color:#111;cursor:pointer;
         -webkit-tap-highlight-color:transparent;min-height:56px}}
 button:active{{transform:scale(.97)}}
 button[disabled]{{opacity:.5}}
 /* Doors are hold-to-open. The fill sweeping across says why a tap did nothing
    far better than the sentence under the buttons does.
    The long lighting action holds too, so it needs all of this as well -- wired
    to holdToAct but styled only as .door, it held with no fill and no touch
    handling, which reads exactly like a dead button.
    isolation:isolate makes the button a stacking context so the -1 fill paints
    above its background rather than behind it; -webkit-touch-callout stops iOS
    taking the press for its own gesture partway through the hold. */
 .door,.light.hold{{position:relative;overflow:hidden;touch-action:none;
        isolation:isolate;-webkit-touch-callout:none;
        user-select:none;-webkit-user-select:none}}
 .door.holding,.light.hold.holding{{border-color:#1a73e8}}
 .door.holding::before,.light.hold.holding::before{{
   content:'';position:absolute;inset:0;transform-origin:left;
   background:rgba(26,115,232,.18);animation:hold-fill 700ms linear forwards;z-index:-1}}
 .door.armed,.light.hold.armed{{border-color:#1a73e8;background:rgba(26,115,232,.3)}}
 @keyframes hold-fill{{from{{transform:scaleX(0)}}to{{transform:scaleX(1)}}}}
 @media(prefers-reduced-motion:reduce){{
   .door.holding::before,.light.hold.holding::before{{
     animation:none;transform:scaleX(1)}}}}
 .stop{{grid-column:1/-1;border-color:#f0c0bd;color:#c5221f;margin-top:.25rem}}
 .hint{{font-size:.85rem;color:#666;margin:.6rem 0 0}}
 .foot{{margin-top:2rem;text-align:center;font-size:.9rem;color:#666}}
 .foot a{{color:#1a73e8}}
 #msg{{margin-top:1rem;padding:.85rem 1rem;border-radius:12px;display:none;font-size:.95rem}}
 #msg.ok{{display:block;background:#e6f4ea;color:#137333}}
 #msg.err{{display:block;background:#fce8e6;color:#c5221f}}
 @media(prefers-color-scheme:dark){{
   body{{background:#0d0d0f;color:#f2f2f4}} .card{{background:#1c1c20}}
   .sub,h2,.off .status{{color:#9a9aa2}}
   button{{background:#26262b;border-color:#3a3a42;color:#f2f2f4}}
   .on .status{{color:#81c995}} .warn .status{{color:#f28b82}}
   .stop{{border-color:#5c2f2c;color:#f28b82}}
   #msg.ok{{background:#122b1a;color:#81c995}} #msg.err{{background:#2d1614;color:#f28b82}}
   .foot{{color:#9a9aa2}} .foot a{{color:#8ab4f8}} .hint{{color:#9a9aa2}}
 }}
</style>

<h1>{e(name)}</h1>
<p class="sub">Heading in? Start the air early.</p>

<div class="card {status_class}">
  <p class="temp">{temp_text}</p>
  <p class="status">{status}</p>
</div>

<h2>Start conditioning for</h2>
<div class="grid">
  {buttons}
  <button type="button" class="stop" data-minutes="0">Stop early</button>
</div>

{door_section}
{light_section}

<p id="msg"></p>
{footer}

<script>
{PASSKEY_JS}
// passkeyRegister/passkeyVerify call api(); the tenant page keeps its own
// minimal fetch wrapper rather than pulling in the whole operator helper set.
async function api(method, path, body) {{
  const res = await fetch(path, {{
    method,
    headers: body ? {{'content-type': 'application/json'}} : {{}},
    body: body ? JSON.stringify(body) : null
  }});
  if (!res.ok) {{
    let d = 'HTTP ' + res.status;
    let code = null;
    try {{ const j = await res.json();
           code = (j.detail && j.detail.code) || null;
           d = (j.detail && j.detail.detail) || j.detail || d; }} catch (e) {{}}
    const err = new Error(d);
    err.code = code;
    err.status = res.status;
    throw err;
  }}
  return res.json().catch(() => null);
}}
const msg = document.getElementById('msg');
const buttons = [...document.querySelectorAll('button')];

async function send(minutes) {{
  buttons.forEach(b => b.disabled = true);
  msg.className = ''; msg.textContent = '';
  try {{
    const res = await fetch('/devices/{device_id}/bypass', {{
      method: 'POST',
      headers: {{'content-type': 'application/json'}},
      body: JSON.stringify({{minutes}})
    }});
    if (!res.ok) throw new Error('HTTP ' + res.status);
    msg.className = 'ok';
    msg.textContent = minutes
      ? 'On its way. The office will be comfortable shortly.'
      : 'Stopped. Back to the normal schedule.';
    // The server settles and re-reads the thermostat before replying, so by the
    // time this runs the state above is already current -- no need to wait out a
    // poll cycle as well.
    setTimeout(() => location.reload(), 400);
  }} catch (err) {{
    // Never claim failure outright: a write can be applied even when the
    // acknowledgement does not come back.
    msg.className = 'err';
    msg.textContent = 'Could not confirm that. Pull down to refresh and check '
                    + 'the status above before trying again.';
    buttons.forEach(b => b.disabled = false);
  }}
}}

buttons.forEach(b => b.addEventListener('click', () => send(+b.dataset.minutes)));

const acting = [...document.querySelectorAll('.door, .light')];
function busy(on) {{ acting.forEach(b => b.disabled = on); }}

async function post(path) {{
  const res = await fetch(path, {{method: 'POST'}});
  if (!res.ok) {{
    let detail = 'HTTP ' + res.status;
    let code = null;
    try {{ const j = await res.json();
           code = (j.detail && j.detail.code) || null;
           detail = (j.detail && j.detail.detail) || j.detail || detail; }}
    catch (e) {{}}
    // Code for the caller to branch on, prose for the tenant to read. This used
    // to surface the code as the message, which worked but showed the tenant
    // "verify_required" on any error the step-up did not swallow.
    const err = new Error(detail);
    err.code = code;
    err.status = res.status;
    throw err;
  }}
  return res.json();
}}

// Hold rather than tap: see holdToAct. A tap cannot open a door from a pocket
// anyway -- the server would demand a Face ID a pocket cannot pass -- but inside
// the verification window it could, and that window exists precisely for the
// walk from the gate to the entrance with the phone put away.
document.querySelectorAll('.door').forEach(b => holdToAct(b, async () => {{
  busy(true);
  msg.className = ''; msg.textContent = '';
  try {{
    // Face ID is prompted only if the server says verification is required, so
    // a second door within the window opens on a single tap.
    const out = await withVerification(() => post('/doors/' + b.dataset.door + '/unlock'));
    msg.className = 'ok';
    msg.textContent = out.lights
      ? 'Open — go ahead. Lights are on.'
      : 'Open — go ahead.';
  }} catch (err) {{
    msg.className = 'err';
    msg.textContent = /NotAllowed|abort/i.test(err.message)
      ? 'Cancelled.'
      : /passkey_required/.test(err.message)
        ? 'Set up Face ID first — link at the bottom of this page.'
        : 'Could not confirm that. Check the door before trying again.';
  }}
  busy(false);
}}));

// The six-hour maintenance action is as expensive to fire by accident as a
// door, so it holds too. Short corridor triggers stay a tap.
document.querySelectorAll('.light').forEach(b => {{
  const fire = async () => {{
    busy(true);
    msg.className = ''; msg.textContent = '';
    try {{
      const out = await post('/lighting/' + b.dataset.light);
      msg.className = 'ok';
      // Already on is the good outcome, not a refusal -- firing the pulse would
      // have switched them off ten minutes later.
      msg.textContent = out && out.already_on
        ? 'Already on — nothing changed.'
        : 'Lights on.';
    }} catch (err) {{
      msg.className = 'err'; msg.textContent = 'Could not turn the lights on.';
    }}
    busy(false);
  }};
  if (b.classList.contains('hold')) holdToAct(b, fire);
  else b.addEventListener('click', fire);
}});
</script>
"""
