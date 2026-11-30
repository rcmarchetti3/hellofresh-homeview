#!/usr/bin/env python3
"""
HelloFresh "This Week's Dinners" — a tiny, login-free web app.

Shows the meals in a HelloFresh box as big tappable cards (with photos) that
open the public recipe page in a new tab / in-app browser, so it's easy to get
back to the list. A simple week switcher lets you browse the previous or next
box too. All HelloFresh access happens server-side via Home Assistant's
hellofresh.get_boxes / hellofresh.get_recipe services, so the HA token is never
exposed to the browser.

Standard library only (plus tzdata for timezone names).
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
import urllib.error
from urllib.parse import parse_qs
from datetime import datetime, timedelta, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("TZ", "America/New_York"))
except Exception:  # pragma: no cover - fallback if tzdata missing
    TZ = None

# ---------------------------------------------------------------------------
# Config (from environment)
# ---------------------------------------------------------------------------
HA_BASE_URL = os.environ.get("HA_BASE_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
# HA calendar entity for HelloFresh deliveries (used only for the delivery date).
# Find it under Developer Tools -> States (calendar.<account>_deliveries).
DELIVERY_CALENDAR_ENTITY = os.environ.get("DELIVERY_CALENDAR_ENTITY", "")
# Auto-reload the list view every N seconds (for a pinned kitchen display). 0 = off.
AUTO_REFRESH_SECS = int(os.environ.get("AUTO_REFRESH_SECS", "3600"))
BOX_OFFSET = int(os.environ.get("BOX_OFFSET", "0"))
# ISO weekday of the actual delivery (Mon=1 .. Sun=7). HelloFresh delivers Sunday.
DELIVERY_ISO_WEEKDAY = int(os.environ.get("DELIVERY_ISO_WEEKDAY", "7"))
CACHE_TTL = int(os.environ.get("CACHE_TTL", "10800"))  # seconds (3h)
APP_TITLE = os.environ.get("APP_TITLE", "This Week's Dinners")
PORT = int(os.environ.get("PORT", "8086"))
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT", "25"))
# How far the week switcher can roam (relative to the current box)
OFFSET_MIN = int(os.environ.get("OFFSET_MIN", "-6"))
OFFSET_MAX = int(os.environ.get("OFFSET_MAX", "2"))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# HelloFresh palette
GREEN = "#91C11E"
GREEN_DK = "#6d9410"
INK = "#2b2b2b"
BG = "#f6f8f1"


# ---------------------------------------------------------------------------
# Home Assistant service calls
# ---------------------------------------------------------------------------
class HAError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(detail)
        self.kind = kind          # "auth" | "network" | "data"
        self.detail = detail


def _now() -> datetime:
    return datetime.now(TZ) if TZ else datetime.now()


def _ha_post(path: str, payload: dict) -> dict:
    url = f"{HA_BASE_URL}{path}"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {HA_TOKEN}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise HAError("auth", f"HTTP {e.code}") from e
        raise HAError("network", f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HAError("network", str(e)) from e
    try:
        return json.loads(body)
    except json.JSONDecodeError as e:
        raise HAError("data", "bad JSON from HA") from e


def _service_response(raw: dict) -> dict:
    return raw.get("service_response", raw) if isinstance(raw, dict) else {}


def _thumb(image_link: str | None) -> str | None:
    """Rewrite a full HelloFresh image to a resized, lossy CDN thumbnail."""
    if not image_link:
        return None
    marker = "/hellofresh_s3/"
    if "hellofresh.com" in image_link and marker in image_link:
        tail = image_link.split(marker, 1)[1]
        return f"https://img.hellofresh.com/f_auto,fl_lossy,q_auto,w_800/hellofresh_s3/{tail}"
    return image_link


# --- delivery date (offset 0 anchor, cached) -------------------------------
_base_lock = threading.Lock()
_base_date: tuple[date | None, float] = (None, 0.0)


def _base_delivery_date() -> date | None:
    """Sunday delivery date for the *current* (offset 0) box, from HA calendar."""
    global _base_date
    if not DELIVERY_CALENDAR_ENTITY:
        return None
    with _base_lock:
        d, ts = _base_date
        if d and (time.time() - ts < CACHE_TTL):
            return d
    today = _now().date()
    start = (today - timedelta(days=10)).isoformat()
    end = (today + timedelta(days=21)).isoformat()
    url = (f"{HA_BASE_URL}/api/calendars/"
           f"{DELIVERY_CALENDAR_ENTITY}?start={start}T00:00:00&end={end}T00:00:00")
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {HA_TOKEN}")
    best = None
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            events = json.loads(resp.read().decode())
        for ev in events or []:
            s = (ev.get("start") or {})
            ds = s.get("date") or (s.get("dateTime") or "")[:10]
            if not ds:
                continue
            try:
                dd = date.fromisoformat(ds)
            except ValueError:
                continue
            if best is None or abs((dd - today).days) < abs((best - today).days):
                best = dd
    except Exception:
        return None
    if best is None:
        return None
    # HA anchors each week on its ISO-Monday; map to the real delivery weekday.
    iso = best.isocalendar()
    try:
        best = date.fromisocalendar(iso[0], iso[1], DELIVERY_ISO_WEEKDAY)
    except ValueError:
        pass
    with _base_lock:
        _base_date = (best, time.time())
    return best


def fetch_box(offset: int) -> dict:
    """Return {meals:[{name,url,thumb}], delivery_date, generated_at}. Raises HAError."""
    raw = _ha_post("/api/services/hellofresh/get_boxes?return_response", {"offset": offset})
    boxes = _service_response(raw).get("boxes", [])
    meals = []
    for m in boxes:
        rec = (m or {}).get("recipe") or {}
        rid = rec.get("id")
        name = rec.get("name")
        url = rec.get("website_url")
        image = rec.get("image_link")
        if rid and (not url or not image):
            # menu objects omit website_url/image; resolve via get_recipe
            try:
                rr = _ha_post("/api/services/hellofresh/get_recipe?return_response",
                              {"recipe_id": rid})
                full = _service_response(rr).get("recipe", {})
                url = full.get("website_url") or url
                name = full.get("name") or name
                image = full.get("image_link") or image
            except HAError:
                pass
        if name:
            meals.append({"id": rid, "name": name.strip(), "url": url,
                          "thumb": _thumb(image)})
    base = _base_delivery_date()
    delivery = (base + timedelta(weeks=offset)).isoformat() if base else None
    return {"meals": meals, "delivery_date": delivery, "generated_at": time.time()}


# ---------------------------------------------------------------------------
# Cache (per offset)
# ---------------------------------------------------------------------------
_cache_lock = threading.Lock()
_cache: dict[int, dict] = {}


def get_box(offset: int, force: bool = False) -> tuple[dict | None, HAError | None]:
    with _cache_lock:
        cached = _cache.get(offset)
        if cached and not force and (time.time() - cached["generated_at"] < CACHE_TTL):
            return cached, None
    try:
        data = fetch_box(offset)
        with _cache_lock:
            _cache[offset] = data
        return data, None
    except HAError as e:
        with _cache_lock:
            stale = _cache.get(offset)
        return (stale, e) if stale else (None, e)


# --- single recipe (cached per id) -----------------------------------------
SERVINGS = int(os.environ.get("SERVINGS", "2"))
_recipe_lock = threading.Lock()
_recipe_cache: dict[str, tuple[dict, float]] = {}


def get_recipe(rid: str) -> tuple[dict | None, HAError | None]:
    with _recipe_lock:
        hit = _recipe_cache.get(rid)
        if hit and (time.time() - hit[1] < CACHE_TTL):
            return hit[0], None
    try:
        rr = _ha_post("/api/services/hellofresh/get_recipe?return_response",
                      {"recipe_id": rid})
        recipe = _service_response(rr).get("recipe", {})
        with _recipe_lock:
            _recipe_cache[rid] = (recipe, time.time())
        return recipe, None
    except HAError as e:
        return None, e


def _dur_minutes(iso: str | None) -> int:
    """'PT1H15M' -> 75 minutes; 0 if unparseable."""
    if not iso or not iso.startswith("PT"):
        return 0
    h = m = 0
    num = ""
    for ch in iso[2:]:
        if ch.isdigit():
            num += ch
        elif ch == "H":
            h = int(num or 0); num = ""
        elif ch == "M":
            m = int(num or 0); num = ""
    return h * 60 + m


def _fmt_minutes(total: int) -> str:
    if total <= 0:
        return ""
    h, m = divmod(total, 60)
    parts = []
    if h:
        parts.append(f"{h} hr")
    if m:
        parts.append(f"{m} min")
    return " ".join(parts)


def _ingredient_lines(recipe: dict) -> list[str]:
    """Join top-level ingredient names with amounts from the chosen yield."""
    amounts: dict[str, tuple] = {}
    chosen = None
    for y in recipe.get("yields", []) or []:
        if y.get("yields") == SERVINGS:
            chosen = y
            break
    if chosen is None and recipe.get("yields"):
        chosen = recipe["yields"][0]
    if chosen:
        for ing in chosen.get("ingredients", []) or []:
            amounts[ing.get("id")] = (ing.get("amount"), ing.get("unit"))
    lines = []
    for ing in recipe.get("ingredients", []) or []:
        name = ing.get("name", "")
        amt, unit = amounts.get(ing.get("id"), (None, None))
        if amt is not None:
            amt_s = (f"{amt:g}" if isinstance(amt, (int, float)) else str(amt))
            unit_s = "" if (unit in (None, "unit")) else f" {unit}"
            lines.append(f"{amt_s}{unit_s} {name}".strip())
        else:
            lines.append(name)
    return lines


def _clean_steps(recipe: dict) -> list[str]:
    out = []
    for s in sorted(recipe.get("steps", []) or [], key=lambda x: x.get("index", 0)):
        txt = " ".join((s.get("instructions") or "").split())
        if txt:
            out.append(txt)
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _fmt_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return date.fromisoformat(iso).strftime("%A, %B %-d")
    except Exception:
        return ""


def _week_label(offset: int) -> str:
    if offset == 0:
        return "This week"
    if offset == -1:
        return "Last week"
    if offset == 1:
        return "Next week"
    if offset < 0:
        return f"{abs(offset)} weeks ago"
    return f"In {offset} weeks"


HEAD = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{_esc(APP_TITLE)}</title>
<meta name="theme-color" content="{GREEN}">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Dinners">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<link rel="icon" type="image/png" sizes="16x16" href="/static/favicon-16.png">
<link rel="mask-icon" href="/static/mask-icon.svg" color="{GREEN}">
<link rel="manifest" href="/manifest.webmanifest">
<style>
  :root {{ --green:{GREEN}; --green-dk:{GREEN_DK}; --ink:{INK}; --bg:{BG}; }}
  * {{ box-sizing:border-box; -webkit-tap-highlight-color:transparent; }}
  html,body {{ margin:0; padding:0; }}
  body {{
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    background:var(--bg); color:var(--ink);
    padding-bottom:env(safe-area-inset-bottom);
  }}
  header {{
    background:var(--green); color:#fff;
    padding:calc(env(safe-area-inset-top) + 22px) 20px 18px;
    text-align:center;
  }}
  header .eyebrow {{ font-size:13px; letter-spacing:.14em; text-transform:uppercase; opacity:.9; font-weight:600; }}
  header h1 {{ margin:6px 0 2px; font-size:26px; font-weight:800; }}
  header .date {{ font-size:15px; opacity:.95; margin-top:2px; }}
  nav.weeknav {{
    display:flex; align-items:center; justify-content:space-between; gap:8px;
    max-width:560px; margin:0 auto; padding:12px 16px 0;
  }}
  nav.weeknav .wk {{
    font-size:14px; font-weight:600; text-decoration:none; color:var(--green-dk);
    background:#fff; border:1px solid #e5e9da; border-radius:999px;
    padding:8px 14px; white-space:nowrap;
  }}
  nav.weeknav .wk.cur {{ color:#5a6350; background:#eef2e4; border-color:#e0e6d2; }}
  nav.weeknav .wk.cur.active {{ color:#fff; background:var(--green); border-color:var(--green); }}
  nav.weeknav .wk.disabled {{ color:#c3c9b6; background:#f1f3ea; border-color:#eceee3; }}
  main {{ max-width:560px; margin:0 auto; padding:14px 16px 28px; }}
  a.card, .card {{
    display:block; background:#fff; border-radius:18px; margin:0 0 16px;
    text-decoration:none; color:var(--ink); overflow:hidden;
    box-shadow:0 1px 3px rgba(0,0,0,.08), 0 8px 22px rgba(109,148,16,.07);
    border:1px solid #eef1e6; transition:transform .08s ease;
  }}
  a.card:active {{ transform:scale(.99); }}
  .thumb {{ width:100%; height:168px; object-fit:cover; display:block; background:#e9eddd; }}
  .cardbody {{ display:flex; align-items:center; gap:12px; padding:14px 16px; }}
  .num {{
    flex:0 0 auto; width:30px; height:30px; border-radius:50%;
    background:var(--green); color:#fff; font-weight:800; font-size:15px;
    display:flex; align-items:center; justify-content:center;
  }}
  .meal {{ flex:1 1 auto; }}
  .meal .name {{ font-size:18px; font-weight:700; line-height:1.25; }}
  .meal .sub {{ font-size:13px; color:#8a9079; margin-top:2px; }}
  .chev {{ flex:0 0 auto; color:var(--green); font-size:24px; font-weight:700; }}
  .card.nolink {{ box-shadow:none; opacity:.9; }}
  .empty, .error {{
    text-align:center; background:#fff; border-radius:16px; padding:34px 22px;
    border:1px solid #eef1e6; margin-top:10px;
  }}
  .empty .big {{ font-size:40px; }}
  .empty h2, .error h2 {{ margin:10px 0 6px; font-size:20px; }}
  .empty p, .error p {{ color:#7a8169; margin:0; font-size:15px; }}
  footer {{ text-align:center; color:#9aa189; font-size:12px; padding:6px 0 22px; }}
  footer a {{ color:var(--green-dk); text-decoration:none; }}
  .stale {{ color:#b8860b; }}

  /* ---- recipe detail ---- */
  .back {{
    display:inline-flex; align-items:center; gap:6px; margin:14px 16px 0;
    color:#fff; text-decoration:none; font-weight:600; font-size:15px;
  }}
  .hero {{ width:100%; max-width:920px; margin:0 auto; display:block; }}
  .hero img {{ width:100%; height:230px; object-fit:cover; display:block; }}
  .rwrap {{ max-width:920px; margin:0 auto; padding:0 16px 40px; }}
  .rtitle {{ font-size:25px; font-weight:800; margin:16px 0 2px; line-height:1.2; }}
  .rhead {{ color:#7a8169; font-size:16px; margin:0 0 12px; }}
  .toplink {{
    display:inline-flex; align-items:center; gap:6px; margin:0 0 16px;
    background:var(--green); color:#fff; text-decoration:none; font-weight:700;
    font-size:15px; padding:10px 16px; border-radius:999px;
  }}
  .cols {{ display:block; }}
  @media (min-width:760px) {{
    .hero img {{ height:300px; border-radius:16px; margin-top:6px; }}
    .cols {{ display:grid; grid-template-columns:0.85fr 1.15fr; gap:36px; align-items:start; }}
    .cols .sec:first-child {{ margin-top:4px; }}
  }}
  .meta {{ display:flex; flex-wrap:wrap; gap:8px; margin:0 0 20px; }}
  .chip {{
    background:#eef2e4; color:#5a6350; border-radius:999px;
    padding:6px 12px; font-size:13px; font-weight:600;
  }}
  .sec {{ font-size:19px; font-weight:800; margin:22px 0 10px; color:var(--green-dk); }}
  ul.ing {{ list-style:none; margin:0; padding:0; }}
  ul.ing li {{
    padding:11px 4px; border-bottom:1px solid #edf0e6; font-size:16px;
    display:flex; align-items:center; gap:10px;
  }}
  ul.ing li:before {{ content:""; flex:0 0 auto; width:8px; height:8px; border-radius:50%; background:var(--green); }}
  ol.steps {{ margin:0; padding:0; list-style:none; counter-reset:s; }}
  ol.steps li {{ position:relative; padding:0 0 18px 44px; counter-increment:s; }}
  ol.steps li:before {{
    content:counter(s); position:absolute; left:0; top:0;
    width:30px; height:30px; border-radius:50%; background:var(--green); color:#fff;
    font-weight:800; display:flex; align-items:center; justify-content:center; font-size:15px;
  }}
  ol.steps li p {{ margin:0; font-size:16px; line-height:1.5; }}
  .orig {{ display:block; text-align:center; margin:26px 0 0; color:#9aa189; font-size:13px; }}
  .orig a {{ color:var(--green-dk); }}
</style>
</head>
<body>
"""


def _week_nav(offset: int) -> str:
    p = ['<nav class="weeknav">']
    if offset > OFFSET_MIN:
        p.append(f'<a class="wk" href="/?offset={offset-1}">&lsaquo; Prev</a>')
    else:
        p.append('<span class="wk disabled">&lsaquo; Prev</span>')
    if offset == 0:
        p.append('<span class="wk cur active">This week</span>')
    else:
        p.append('<a class="wk cur" href="/?offset=0">This week</a>')
    if offset < OFFSET_MAX:
        p.append(f'<a class="wk" href="/?offset={offset+1}">Next &rsaquo;</a>')
    else:
        p.append('<span class="wk disabled">Next &rsaquo;</span>')
    p.append('</nav>')
    return "".join(p)


def render_page(data: dict | None, err: HAError | None, offset: int) -> str:
    now = _now()
    out = [HEAD, '<header>', '<div class="eyebrow">HelloFresh</div>',
           f'<h1>{_esc(APP_TITLE)}</h1>']
    date_line = _fmt_date(data.get("delivery_date")) if data else ""
    if date_line:
        word = "Delivered" if offset <= 0 else "Delivery"
        out.append(f'<div class="date">{word} {_esc(date_line)}</div>')
    else:
        out.append(f'<div class="date">{_esc(_week_label(offset))}</div>')
    out.append('</header>')
    out.append(_week_nav(offset))
    out.append('<main>')

    if data and data.get("meals"):
        for i, m in enumerate(data["meals"], 1):
            name = _esc(m["name"])
            img = (f'<img class="thumb" src="{_esc(m["thumb"])}" alt="{name}" loading="lazy">'
                   if m.get("thumb") else '')
            if m.get("id"):
                out.append(
                    f'<a class="card" href="/recipe?id={_esc(m["id"])}&amp;offset={offset}">'
                    f'{img}<div class="cardbody"><span class="num">{i}</span>'
                    f'<span class="meal"><span class="name">{name}</span>'
                    f'<span class="sub">Tap to view the recipe</span></span>'
                    f'<span class="chev">&rsaquo;</span></div></a>'
                )
            else:
                out.append(
                    f'<div class="card nolink">{img}<div class="cardbody">'
                    f'<span class="num">{i}</span>'
                    f'<span class="meal"><span class="name">{name}</span>'
                    f'<span class="sub">Recipe link unavailable</span></span></div></div>'
                )
        if err:
            out.append('<footer><span class="stale">Showing last saved menu — '
                       'couldn’t refresh just now.</span></footer>')
    elif err:
        msg = ("The kitchen needs to be reconnected (HelloFresh sign-in). Ask Rich 🙂"
               if err.kind == "auth" else
               "Couldn’t reach the kitchen right now. Please try again in a bit.")
        out.append(f'<div class="error"><div class="empty big">🍳</div>'
                   f'<h2>Hmm, no menu yet</h2><p>{_esc(msg)}</p></div>')
    else:
        out.append('<div class="empty"><div class="big">🌱</div>'
                   '<h2>No box this week</h2><p>Looks like a night off from HelloFresh. Enjoy!</p></div>')

    out.append('</main>')
    out.append(f'<footer>Updated {now.strftime("%-I:%M %p")} · '
               f'<a href="/?offset={offset}&refresh=1">refresh</a></footer>')
    if AUTO_REFRESH_SECS > 0:
        # Keep a pinned kitchen display current without manual reloads.
        out.append(
            f'<script>setTimeout(function(){{'
            f'if(document.visibilityState==="visible")location.reload();'
            f'}},{AUTO_REFRESH_SECS * 1000});</script>'
        )
    out.append('</body></html>')
    return "".join(out)


def render_recipe(recipe: dict | None, err: HAError | None, offset: int) -> str:
    out = [HEAD, '<header style="padding-bottom:12px">',
           f'<a class="back" href="/?offset={offset}">&lsaquo; Back to the week</a>',
           '</header>']
    if not recipe:
        msg = ("Couldn’t load this recipe right now. Please try again."
               if not err or err.kind != "auth"
               else "The kitchen needs reconnecting. Ask Rich 🙂")
        out.append(f'<div class="rwrap"><div class="error" style="margin-top:18px">'
                   f'<div class="empty big">🍳</div><h2>Recipe unavailable</h2>'
                   f'<p>{_esc(msg)}</p></div></div></body></html>')
        return "".join(out)

    name = _esc(recipe.get("name", "Recipe"))
    headline = _esc(recipe.get("headline", ""))
    thumb = _thumb(recipe.get("image_link"))
    ings = _ingredient_lines(recipe)
    steps = _clean_steps(recipe)
    url = recipe.get("website_url")

    # schema.org/Recipe JSON-LD so "recipe mode" readers (HomeView etc.) detect it
    out.append(_recipe_jsonld(recipe, ings, steps, thumb))

    if thumb:
        out.append(f'<div class="hero"><img src="{_esc(thumb)}" alt="{name}"></div>')
    out.append('<div class="rwrap">')
    out.append(f'<div class="rtitle">{name}</div>')
    if headline:
        out.append(f'<div class="rhead">{headline}</div>')

    if url:
        out.append(f'<a class="toplink" href="/go?u={_esc(url)}">'
                   f'View full recipe on HelloFresh &rsaquo;</a>')

    chips = []
    t = _fmt_minutes(max(_dur_minutes(recipe.get("total_time")),
                         _dur_minutes(recipe.get("prep_time"))))
    if t:
        chips.append(f'⏱ {t}')
    diff = recipe.get("difficulty")
    if diff:
        chips.append(["", "Easy", "Medium", "Hard"][diff] if diff <= 3 else "Hard")
    chips.append(f'🍽 {SERVINGS} servings')
    for n in recipe.get("nutrition", []) or []:
        if n.get("name") == "Calories":
            chips.append(f'{int(n.get("amount", 0))} {n.get("unit", "kcal")}')
            break
    out.append('<div class="meta">' + "".join(f'<span class="chip">{_esc(c)}</span>'
                                              for c in chips if c) + '</div>')

    out.append('<div class="cols">')
    if ings:
        out.append('<section><div class="sec">Ingredients</div><ul class="ing">')
        out += [f'<li>{_esc(x)}</li>' for x in ings]
        out.append('</ul></section>')
    if steps:
        out.append('<section><div class="sec">Instructions</div><ol class="steps">')
        out += [f'<li><p>{_esc(x)}</p></li>' for x in steps]
        out.append('</ol></section>')
    out.append('</div>')
    out.append('</div></body></html>')
    return "".join(out)


def _recipe_jsonld(recipe: dict, ings: list[str], steps: list[str],
                   thumb: str | None) -> str:
    """Emit schema.org/Recipe structured data for recipe-mode readers."""
    total = max(_dur_minutes(recipe.get("total_time")),
                _dur_minutes(recipe.get("prep_time")))
    data = {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "name": recipe.get("name", ""),
        "author": {"@type": "Organization", "name": "HelloFresh"},
    }
    desc = recipe.get("headline") or recipe.get("description")
    if desc:
        data["description"] = desc
    if thumb:
        full = recipe.get("image_link")
        data["image"] = [u for u in (thumb, full) if u]
    if ings:
        data["recipeIngredient"] = ings
    if steps:
        data["recipeInstructions"] = [
            {"@type": "HowToStep", "text": s} for s in steps
        ]

    def _iso(mins: int) -> str:
        h, m = divmod(mins, 60)
        return f"PT{h}H{m}M" if h else f"PT{m}M"

    prep = _dur_minutes(recipe.get("prep_time"))
    cook = _dur_minutes(recipe.get("total_time"))
    if prep:
        data["prepTime"] = _iso(prep)
    if cook:
        data["cookTime"] = _iso(cook)
    if total:
        data["totalTime"] = _iso(total)
    data["recipeYield"] = f"{SERVINGS} servings"
    for n in recipe.get("nutrition", []) or []:
        if n.get("name") == "Calories":
            data["nutrition"] = {
                "@type": "NutritionInformation",
                "calories": f'{int(n.get("amount", 0))} {n.get("unit", "kcal")}',
            }
            break
    # </ safe inside a JSON-LD script tag
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return f'<script type="application/ld+json">{blob}</script>'


MANIFEST = json.dumps({
    "name": APP_TITLE,
    "short_name": "Dinners",
    "start_url": "/",
    "display": "standalone",
    "background_color": BG,
    "theme_color": GREEN,
    "icons": [
        {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png",
         "purpose": "any maskable"},
    ],
})


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
def _parse_offset(query: str) -> int:
    for part in query.split("&"):
        if part.startswith("offset="):
            try:
                v = int(part.split("=", 1)[1])
            except ValueError:
                return BOX_OFFSET
            return max(OFFSET_MIN, min(OFFSET_MAX, v))
    return BOX_OFFSET


class Handler(BaseHTTPRequestHandler):
    server_version = "dinners/1.1"

    def _send(self, code, body, ctype="text/html; charset=utf-8", cache=False):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        force = "refresh=1" in query
        offset = _parse_offset(query)

        if path == "/healthz":
            return self._send(200, "ok", "text/plain")
        if path == "/favicon.ico":
            return self._serve_static("/static/favicon.ico")
        if path == "/manifest.webmanifest":
            return self._send(200, MANIFEST, "application/manifest+json", cache=True)
        if path.startswith("/static/"):
            return self._serve_static(path)
        if path == "/api/box":
            data, err = get_box(offset, force)
            payload = {"ok": err is None, "offset": offset, "data": data,
                       "error": (err.kind if err else None)}
            return self._send(200, json.dumps(payload), "application/json")
        if path == "/recipe":
            q = parse_qs(query)
            rid = (q.get("id") or [""])[0]
            if not rid:
                return self._send(404, "Not found", "text/plain")
            recipe, err = get_recipe(rid)
            return self._send(200, render_recipe(recipe, err, offset))
        if path == "/go":
            dest = (parse_qs(query).get("u") or [""])[0]
            if dest.startswith("https://www.hellofresh.com/"):
                self.send_response(302)
                self.send_header("Location", dest)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            return self._send(400, "Bad redirect", "text/plain")
        if path == "/":
            data, err = get_box(offset, force)
            return self._send(200, render_page(data, err, offset))
        return self._send(404, "Not found", "text/plain")

    def _serve_static(self, path):
        name = os.path.basename(path)
        fp = os.path.join(STATIC_DIR, name)
        if not os.path.isfile(fp) or not os.path.realpath(fp).startswith(os.path.realpath(STATIC_DIR)):
            return self._send(404, "Not found", "text/plain")
        ctype = {".png": "image/png", ".ico": "image/x-icon",
                 ".svg": "image/svg+xml"}.get(os.path.splitext(name)[1],
                                              "application/octet-stream")
        with open(fp, "rb") as f:
            self._send(200, f.read(), ctype, cache=True)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}")


def main():
    if not HA_TOKEN:
        print("WARNING: HA_TOKEN is empty — the app cannot reach Home Assistant.")
    print(f"Dinners app on :{PORT}  HA={HA_BASE_URL}  offset={BOX_OFFSET}  ttl={CACHE_TTL}s")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
