import streamlit as st
import json, os, uuid, re, html, base64, mimetypes
import psycopg2
from psycopg2 import pool as pg_pool
from psycopg2.extras import RealDictCursor
import time
from datetime import datetime, date
from pathlib import Path
from urllib.parse import urlencode
import pandas as pd
import hashlib, hmac, secrets as _secrets
import streamlit.components.v1 as components

ROOT = Path(__file__).parent
ASSETS = ROOT / "assets"
UPLOADS = ASSETS / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)
FREE_SHIP_AT, SHIP_FEE, PAGE_SIZE = 999, 79, 12
HOME_MAX = 12  # products per home section (4 per row, extra rows go below)
FAVICON = ASSETS / "favicon.svg"

# ---------------------------------------------------------------------------
# Brand mark (traced from the original A SQUARE logo)
# ---------------------------------------------------------------------------
_GREEN = [(34.3, 11.2), (48.7, 35.5), (41.5, 41), (34.5, 29.2), (24.5, 45.5), (32.5, 46.2), (4.5, 63)]
_RED = [(49, 37.8), (64, 63), (52.5, 63), (46, 51.5), (35, 63), (22.2, 63)]

def _poly(pts, sc, ox, oy):
    return "M" + " L".join(f"{(x - 4.5) * sc + ox:.2f} {(y - 11.2) * sc + oy:.2f}" for x, y in pts) + " Z"

def mark_svg_body(sc, ox, oy):
    return f'<path d="{_poly(_GREEN, sc, ox, oy)}" fill="#25E87A"/><path d="{_poly(_RED, sc, ox, oy)}" fill="#EB1A2A"/>'

# Used only if assets/logo_dark.svg is missing
LOGO_SVG_FALLBACK = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 360 110" role="img" aria-label="A SQUARE">'
    + mark_svg_body(1.75, 10, 11)
    + '<text x="132" y="66" font-family="Poppins, Arial, sans-serif" font-weight="700" font-size="38" letter-spacing="2" fill="#FFFFFF">A SQUARE</text>'
    + '<text x="133" y="88" font-family="Poppins, Arial, sans-serif" font-weight="500" font-size="11" letter-spacing="2.4" fill="#25E87A">· WEAR YOUR IDENTITY.</text></svg>')

def svg_uri(svg): return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()

# Branded placeholder: shown whenever a real image is missing or fails to load
PLACEHOLDER = svg_uri(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 500"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#16231b"/><stop offset="1" stop-color="#080B09"/></linearGradient></defs>'
    '<rect width="400" height="500" fill="url(#g)"/><g opacity=".9">' + mark_svg_body(3.2, 105, 165) + '</g></svg>')

def read_asset(name, fallback):
    try: return (ASSETS / name).read_text(encoding="utf-8")
    except OSError: return fallback

st.set_page_config(page_title="A SQUARE | Wear Your Identity", page_icon=str(FAVICON) if FAVICON.exists() else "🟩",
                   layout="wide", initial_sidebar_state="collapsed")

# ============================ DATABASE (SUPABASE POSTGRESQL) ============================
class HybridRow(dict):
    """Mapping row that supports both row["column"] and row[0] access."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class PgCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rowcount = cursor.rowcount
        self.columns = [d[0] for d in cursor.description] if cursor.description else []

    def fetchone(self):
        try:
            row = self._cursor.fetchone()
            return HybridRow(row) if row is not None else None
        finally:
            self._cursor.close()

    def fetchall(self):
        try:
            return [HybridRow(row) for row in self._cursor.fetchall()]
        finally:
            self._cursor.close()

    def __iter__(self):
        try:
            for row in self._cursor:
                yield HybridRow(row)
        finally:
            self._cursor.close()


class PgConnection:
    """Small compatibility wrapper for the app's existing execute/commit pattern.
    Connections come from a shared pool, so close() hands the connection back instead of closing it."""
    def __init__(self, raw, pool=None):
        self.raw, self._pool, self._done = raw, pool, False

    def execute(self, sql, params=None):
        # Existing app SQL uses SQLite-style ? placeholders; psycopg2 uses %s.
        sql = sql.replace("?", "%s")
        cur = self.raw.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql, params or ())
        wrapped = PgCursor(cur)
        if cur.description is None:  # DML/transaction statements have no result set.
            cur.close()
        return wrapped

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        if self._done: return
        self._done = True
        if self._pool is None:
            try: self.raw.close()
            except Exception: pass
            return
        try:
            self.raw.rollback()          # never hand back a connection with an open transaction
            self._pool.putconn(self.raw)
        except Exception:
            try: self._pool.putconn(self.raw, close=True)
            except Exception: pass

    def __del__(self):                   # connections dropped by st.rerun()/st.stop() still go back to the pool
        try: self.close()
        except Exception: pass


def _db_url():
    try:
        database_url = st.secrets["SUPABASE_DB_URL"]
    except Exception:
        database_url = os.getenv("SUPABASE_DB_URL", "")
    if not database_url:
        raise RuntimeError(
            "SUPABASE_DB_URL is missing. Add it to .streamlit/secrets.toml locally "
            "or to Streamlit Community Cloud → App settings → Secrets."
        )
    return database_url

_PG_OPTS = dict(sslmode="require", connect_timeout=10, application_name="a-square-streamlit",
                keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)

@st.cache_resource(show_spinner=False)
def _get_pool(database_url):
    return pg_pool.ThreadedConnectionPool(1, 20, database_url, **_PG_OPTS)

def db():
    database_url = _db_url()
    pl = _get_pool(database_url)
    for _ in range(3):
        try:
            raw = pl.getconn()
        except pg_pool.PoolError:        # pool is full: use a one-off connection instead of waiting
            return PgConnection(psycopg2.connect(database_url, **_PG_OPTS))
        try:                             # drop connections the server closed while idle
            if raw.closed: raise psycopg2.InterfaceError("closed")
            cur = raw.cursor(); cur.execute("SELECT 1"); cur.close(); raw.rollback()
            return PgConnection(raw, pl)
        except Exception:
            try: pl.putconn(raw, close=True)
            except Exception: pass
    return PgConnection(psycopg2.connect(database_url, **_PG_OPTS))


def read_df(sql, con):
    cur = con.execute(sql)
    rows = cur.fetchall()
    return pd.DataFrame(rows, columns=cur.columns)


# ============================ HELPERS ============================
def money(v): return f"₹{v:,.0f}"
def esc(s): return html.escape(str(s))

@st.cache_data(show_spinner=False)
def _file_uri(path, mtime):
    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(Path(path).read_bytes()).decode()

def img_src(path):
    """Return something a browser can load. Remote URLs pass through; local files
    (admin uploads, assets/…) are inlined as data URIs, because the browser cannot
    open server file paths. Missing files fall back to the branded placeholder."""
    p = str(path or "").strip()
    if p.startswith(("http://", "https://", "data:")): return p
    f = Path(p) if Path(p).is_absolute() else ROOT / p
    try:
        if f.is_file(): return _file_uri(str(f), f.stat().st_mtime)
    except OSError: pass
    return PLACEHOLDER

def _css_url(value):
    """Escape a URL for a quoted CSS url() value."""
    return str(value).replace("\\", "%5C").replace('"', "%22").replace("'", "%27").replace("\n", "").replace("\r", "")

def bg(path, extra=""):
    """CSS background with a built-in fallback if the real image fails to load."""
    return f'{extra}background-image:url("{_css_url(img_src(path))}"),url("{PLACEHOLDER}")'

def cat_image(cat, default):
    for ext in ("jpg", "jpeg", "png", "webp"):
        f = ASSETS / "categories" / f"{re.sub(r'[^a-z0-9]+', '-', cat.lower())}.{ext}"
        if f.is_file(): return str(f)
    return default

@st.cache_data(ttl=30, show_spinner=False)
def _content_all():
    con = db(); rows = con.execute("SELECT k,v FROM site_content").fetchall(); con.close()
    return {r["k"]: r["v"] for r in rows}

def content(k): return _content_all().get(k, "") or ""

def once(key, ttl=8):
    """True the first time in `ttl` seconds. Stops double-clicks and repeated submits from running an action twice."""
    now = time.time()
    if now - st.session_state.get(key, 0) < ttl: return False
    st.session_state[key] = now; return True

def digits(s): return re.sub(r"\D", "", s or "")

def intl(s):
    """Phone number -> international digits for wa.me / tel: links (10-digit numbers get India's +91)."""
    d = digits(s)
    return "91" + d if len(d) == 10 else d

def clean_url(v, base):
    """Accept a full link or just a handle (@asquare) and return a safe http(s) URL."""
    v = (v or "").strip()
    if not v: return ""
    if re.match(r"https?://", v, re.I): return v
    return base + v.lstrip("@/")

SOC = {
    "instagram": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><rect x="3" y="3" width="18" height="18" rx="5.2"/><circle cx="12" cy="12" r="4.2"/><circle cx="17.4" cy="6.6" r="1.1" fill="currentColor" stroke="none"/></svg>',
    "facebook": '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M13.6 21.5v-8.2h2.8l.5-3.3h-3.3V7.9c0-.9.4-1.7 1.8-1.7h1.6V3.4c-.3 0-1.300-.2-2.500-.2-2.600 0-4.300 1.600-4.300 4.400V10H7.400v3.300h2.800v8.200z"/></svg>',
    "whatsapp": '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12.04 2a9.9 9.9 0 0 0-8.5 14.9L2 22l5.3-1.4A9.9 9.9 0 1 0 12.04 2zm0 1.8a8.1 8.1 0 1 1-4.2 15l-.3-.2-3.100.8.8-3-.2-.3a8.1 8.1 0 0 1 7-12.300zM8.700 7.300c-.2 0-.5.1-.7.400-.3.300-1 1-1 2.400s1 2.800 1.200 3c.1.200 2 3.200 5 4.400 2.500 1 3 .8 3.500.7.600-.1 1.700-.7 1.900-1.400.2-.7.2-1.200.2-1.400-.1-.1-.3-.2-.6-.3l-1.800-.9c-.3-.1-.5-.1-.7.100l-.8 1c-.1.200-.3.200-.6.100a6.600 6.600 0 0 1-3.200-2.800c-.2-.4.200-.4.700-1.300.1-.2 0-.3 0-.5l-.8-1.800c-.2-.5-.4-.4-.6-.4z"/></svg>',
}
PHONE_ICO = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 4h4l2 5-2.500 1.500a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2z"/></svg>'
MAIL_ICO = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/></svg>'
PIN_ICO = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 21s7-6.300 7-12a7 7 0 0 0-14 0c0 5.700 7 12 7 12z"/><circle cx="12" cy="9" r="2.500"/></svg>'

def social_links():
    """(instagram_url, facebook_url, whatsapp_url, whatsapp_digits) from the admin settings."""
    ig = clean_url(content("instagram"), "https://instagram.com/")
    fb = clean_url(content("facebook"), "https://facebook.com/")
    wa = intl(content("whatsapp"))
    wa_url = f"https://wa.me/{wa}?text=" + "Hi%20A%20SQUARE%2C%20I%20need%20some%20help." if wa else ""
    return ig, fb, wa_url, wa

def socials_html():
    ig, fb, wa_url, _ = social_links()
    out = ""
    if wa_url: out += f'<a class="soc wa" target="_blank" rel="noopener noreferrer" href="{esc(wa_url)}" aria-label="Chat on WhatsApp" title="WhatsApp">{SOC["whatsapp"]}</a>'
    if ig: out += f'<a class="soc ig" target="_blank" rel="noopener noreferrer" href="{esc(ig)}" aria-label="Instagram" title="Instagram">{SOC["instagram"]}</a>'
    if fb: out += f'<a class="soc fb" target="_blank" rel="noopener noreferrer" href="{esc(fb)}" aria-label="Facebook" title="Facebook">{SOC["facebook"]}</a>'
    return out

@st.cache_data(ttl=60, show_spinner=False)
def load_catalog(_v=0):
    con = db(); rows = [dict(r) for r in con.execute("SELECT * FROM products WHERE active=1 ORDER BY featured DESC,id DESC")]; con.close()
    for p in rows:
        p["sizes_l"] = [v.strip() for v in str(p.get("sizes") or "").split(",") if v.strip()]
        p["colors_l"] = [v.strip() for v in str(p.get("colors") or p.get("color") or "").split(",") if v.strip()]
        try:
            parsed = json.loads(p.get("images") or "[]")
            if isinstance(parsed, str): parsed = [parsed]
            p["images_l"] = [v for v in parsed if isinstance(v, str) and v.strip()] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            p["images_l"] = []
        if not p["images_l"] and p.get("image"):
            p["images_l"] = [p["image"]]
        p["price"] = float(p.get("price") or 0)
        p["mrp"] = float(p.get("mrp") or 0)
        p["stock"] = int(p.get("stock") or 0)
        p["disc"] = round((1 - p["price"] / p["mrp"]) * 100) if p["mrp"] > p["price"] > 0 else 0
    return rows

# ============================ PRODUCT IMAGE SLIDER ============================
GALLERY_TPL = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}html,body{margin:0;background:transparent;font-family:'DM Sans',Arial,sans-serif;overflow:hidden}
#g{position:relative;width:100%}
.stage{position:relative;border-radius:14px;border:1px solid #26332B;overflow:hidden;background:#111713;aspect-ratio:4/5}
.track{display:flex;height:100%;overflow-x:auto;overflow-y:hidden;scroll-snap-type:x mandatory;scroll-behavior:smooth;scrollbar-width:none;-webkit-overflow-scrolling:touch;cursor:grab}
.track::-webkit-scrollbar{display:none}
.slide{flex:0 0 100%;height:100%;scroll-snap-align:center;scroll-snap-stop:always}
.slide img{width:100%;height:100%;object-fit:cover;display:block;user-select:none;-webkit-user-drag:none}
.nav{position:absolute;top:50%;transform:translateY(-50%);width:42px;height:42px;border-radius:50%;border:1px solid rgba(255,255,255,.25);background:rgba(8,11,9,.72);color:#F8FAF8;font-size:24px;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;z-index:3;padding:0}
.nav:hover{background:#27D17F;color:#05140b}.prev{left:12px}.next{right:12px}
.cnt{position:absolute;top:12px;right:12px;background:rgba(8,11,9,.72);color:#F8FAF8;font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;z-index:3}
.dots{position:absolute;bottom:12px;left:0;right:0;display:flex;justify-content:center;gap:6px;z-index:3}
.dots i{width:8px;height:8px;border-radius:99px;background:rgba(255,255,255,.5);cursor:pointer;transition:all .2s}.dots i.on{background:#27D17F;width:22px}
.thumbs{display:flex;gap:8px;margin-top:8px;overflow-x:auto;scrollbar-width:none}
.thumbs button{flex:0 0 calc(20% - 7px);aspect-ratio:1;padding:0;border-radius:10px;border:2px solid #26332B;overflow:hidden;background:#111713;cursor:pointer;opacity:.65}
.thumbs button.on{border-color:#27D17F;opacity:1}
.thumbs img{width:100%;height:100%;object-fit:cover;display:block}
.single .nav,.single .dots,.single .cnt,.single .thumbs{display:none}
</style></head><body>
<div id="g"><div class="stage"><div class="track" id="tr"></div>
<button class="nav prev" id="pv" aria-label="Previous image">&#8249;</button><button class="nav next" id="nx" aria-label="Next image">&#8250;</button>
<div class="cnt" id="cnt"></div><div class="dots" id="dots"></div></div><div class="thumbs" id="th"></div></div>
<script>
const imgs=__IMGS__, PH=__PH__, ALT=__ALT__, n=imgs.length;
const g=document.getElementById('g'), tr=document.getElementById('tr'), dots=document.getElementById('dots'), th=document.getElementById('th'), cnt=document.getElementById('cnt');
if(n<2) g.classList.add('single');
function mk(s){const im=new Image(); im.alt=ALT; im.draggable=false; im.onerror=()=>{im.onerror=null; im.src=PH}; im.src=s; return im}
imgs.forEach((s,i)=>{
  const d=document.createElement('div'); d.className='slide'; d.appendChild(mk(s)); tr.appendChild(d);
  const dt=document.createElement('i'); dt.onclick=()=>go(i); dots.appendChild(dt);
  const b=document.createElement('button'); b.type='button'; b.setAttribute('aria-label','Show image '+(i+1)); b.appendChild(mk(s)); b.onclick=()=>go(i); th.appendChild(b);
});
let cur=0;
function mark(i){cur=i;
  [...dots.children].forEach((e,k)=>e.classList.toggle('on',k===i));
  [...th.children].forEach((e,k)=>e.classList.toggle('on',k===i));
  cnt.textContent=(i+1)+' / '+n;
  const t=th.children[i]; if(t) th.scrollTo({left:t.offsetLeft-th.clientWidth/2+t.clientWidth/2,behavior:'smooth'});
}
function go(i){ if(i<0) i=n-1; if(i>=n) i=0; tr.scrollTo({left:i*tr.clientWidth,behavior:'smooth'}); mark(i); }
tr.addEventListener('scroll',()=>{const i=Math.round(tr.scrollLeft/tr.clientWidth); if(i!==cur) mark(i)},{passive:true});
document.getElementById('pv').onclick=()=>go(cur-1);
document.getElementById('nx').onclick=()=>go(cur+1);
document.addEventListener('keydown',e=>{if(e.key==='ArrowLeft')go(cur-1); if(e.key==='ArrowRight')go(cur+1)});
/* mouse drag (touch screens already swipe natively) */
let down=false,sx=0,sl=0;
tr.addEventListener('pointerdown',e=>{if(e.pointerType!=='mouse')return; down=true; sx=e.clientX; sl=tr.scrollLeft; tr.style.scrollBehavior='auto'; tr.style.scrollSnapType='none'; tr.style.cursor='grabbing'; tr.setPointerCapture(e.pointerId)});
tr.addEventListener('pointermove',e=>{if(down) tr.scrollLeft=sl-(e.clientX-sx)});
function end(e){ if(!down) return; down=false; tr.style.cursor=''; tr.style.scrollSnapType=''; tr.style.scrollBehavior='';
  const w=tr.clientWidth, d=sx-e.clientX; let i=Math.round(sl/w); if(d>50) i++; else if(d<-50) i--; go(Math.max(0,Math.min(n-1,i))); }
tr.addEventListener('pointerup',end); tr.addEventListener('pointercancel',end);
/* size the iframe to its content so nothing is cut off */
function fit(){try{ if(window.frameElement) window.frameElement.style.height=(Math.ceil(g.getBoundingClientRect().height)+2)+'px'; }catch(e){}}
window.addEventListener('resize',()=>{fit(); tr.style.scrollBehavior='auto'; tr.scrollLeft=cur*tr.clientWidth; tr.style.scrollBehavior=''});
if(window.ResizeObserver) new ResizeObserver(fit).observe(g);
mark(0); fit();
</script></body></html>"""

def gallery(images):
    srcs = [img_src(i) for i in images if i] or [PLACEHOLDER]
    dump = lambda v: json.dumps(v).replace("</", "<\\/")
    return GALLERY_TPL.replace("__IMGS__", dump(srcs)).replace("__PH__", dump(PLACEHOLDER)).replace("__ALT__", dump(""))


qp = st.query_params
if "sid" not in qp:
    qp["sid"] = uuid.uuid4().hex
SID = qp["sid"] if re.fullmatch(r"[0-9a-f]{32}", qp.get("sid", "")) else uuid.uuid4().hex

def url(**kw):
    return "?" + urlencode({"sid": SID, **{k: v for k, v in kw.items() if v not in (None, "")}})

# ============================ ACCOUNTS: CUSTOMERS + ADMIN (stored in Supabase) ============================
SESSION_DAYS, MAX_FAILS, LOCK_MIN = 7, 5, 10

def _secret(name, default=""):
    try: v = st.secrets[name]
    except Exception: v = os.getenv(name, default)
    return str(v or default)

ADMIN_ID = _secret("ASQUARE_ADMIN_ID", "admin").strip()
ADMIN_PW = _secret("ASQUARE_ADMIN_PASSWORD")

@st.cache_resource(show_spinner=False)
def verify_schema():
    """Check the account schema without changing the user's Supabase database."""
    required = {
        "customers": {"id", "name", "email", "phone", "password_hash", "created_at", "last_login", "avatar_url"},
        "auth_sessions": {"sid", "role", "customer_id", "expires_at"},
        "login_attempts": {"k", "fails", "locked_until"},
        "password_resets": {"email", "code_hash", "expires_at", "tries", "sent_at"},
        "orders": {"customer_id", "cancel_reason", "cancelled_at"},
    }
    con = db()
    try:
        missing = {}
        for table, expected in required.items():
            found = {r["column_name"] for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=?", (table,)
            ).fetchall()}
            if not found:
                missing[table] = sorted(expected)
            elif expected - found:
                missing[table] = sorted(expected - found)
    finally:
        con.close()
    if missing:
        details = "; ".join(f"{table}: {', '.join(cols)}" for table, cols in missing.items())
        raise RuntimeError(
            "A SQUARE account database migration is required before the app can start. "
            "Run account_schema_migration.sql in Supabase SQL Editor, then restart the app. "
            f"Missing schema items: {details}"
        )
    return True

verify_schema()

def hash_pw(pw):
    salt, it = _secrets.token_hex(16), 240_000
    return f"pbkdf2${it}${salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(salt), it).hex()}"

def check_pw(pw, stored):
    try:
        _, it, salt, dk = (stored or "").split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it)).hex(), dk)
    except Exception:
        return False

def is_locked(key):
    con = db()
    con.execute("DELETE FROM login_attempts WHERE k=? AND locked_until IS NOT NULL AND locked_until<=now()", (key,))
    r = con.execute("SELECT 1 FROM login_attempts WHERE k=? AND locked_until>now()", (key,)).fetchone()
    con.commit(); con.close(); return bool(r)

def note_fail(key):
    con = db()
    con.execute("""INSERT INTO login_attempts(k,fails) VALUES(?,1) ON CONFLICT(k) DO UPDATE SET fails=login_attempts.fails+1,
        locked_until=CASE WHEN login_attempts.fails+1>=? THEN now()+interval '%d minutes' ELSE login_attempts.locked_until END""" % LOCK_MIN, (key, MAX_FAILS))
    con.commit(); con.close()

def clear_fails(key):
    con = db(); con.execute("DELETE FROM login_attempts WHERE k=?", (key,)); con.commit(); con.close()

def rotate_sid():
    """Replace the public guest/cart identifier before creating an authenticated session."""
    global SID
    SID = uuid.uuid4().hex
    qp["sid"] = SID


def start_session(role, customer_id=None):
    con = db()
    con.execute("DELETE FROM auth_sessions WHERE expires_at<now()")
    con.execute("""INSERT INTO auth_sessions(sid,role,customer_id,expires_at) VALUES(?,?,?,now()+interval '%d days')
        ON CONFLICT(sid,role) DO UPDATE SET customer_id=EXCLUDED.customer_id, expires_at=EXCLUDED.expires_at""" % SESSION_DAYS, (SID, role, customer_id))
    con.commit(); con.close()

def end_session(role):
    con = db(); con.execute("DELETE FROM auth_sessions WHERE sid=? AND role=?", (SID, role)); con.commit(); con.close()

def load_auth():
    con = db()
    rows = con.execute("""SELECT s.role,s.customer_id,c.name,c.email,c.phone,c.avatar_url FROM auth_sessions s
        LEFT JOIN customers c ON c.id=s.customer_id WHERE s.sid=? AND s.expires_at>now()""", (SID,)).fetchall()
    con.close()
    admin, user = False, None
    for r in rows:
        if r["role"] == "admin": admin = True
        elif r["role"] == "customer" and r["customer_id"] and r["email"]:
            user = {"id": r["customer_id"], "name": r["name"], "email": r["email"], "phone": r["phone"] or "", "avatar": r["avatar_url"] or ""}
    return admin, user

IS_ADMIN, USER = load_auth()
OWNER = f"c{USER['id']}" if USER else SID   # carts + wishlists follow the customer once logged in

# ---------------- profile picture (stored in your Supabase Storage bucket) ----------------
AVATAR_MAX = 2_000_000

def _storage_bucket():
    try:
        sb_url, sb_key = st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_SERVICE_ROLE_KEY"]
    except Exception:
        sb_url, sb_key = os.getenv("SUPABASE_URL", ""), os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not sb_url or not sb_key: raise RuntimeError("Image storage is not configured.")
    from supabase import create_client
    return create_client(sb_url, sb_key).storage.from_("product-images")

def _avatar_path(u):
    m = re.search(r"/product-images/(avatars/[^?]+)", u or ""); return m.group(1) if m else None

def _drop_avatar_file(old_url):
    p = _avatar_path(old_url)
    if p:
        try: _storage_bucket().remove([p])
        except Exception: pass

def save_avatar(customer_id, f, old_url):
    """Returns an error message, or None when the photo was saved."""
    data, ext = f.getvalue(), Path(f.name).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"): return "Please choose a JPG, PNG or WebP image."
    if len(data) > AVATAR_MAX: return "The photo must be under 2 MB."
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")): return "That file is not a valid image."
    try:
        bucket = _storage_bucket(); path = f"avatars/{customer_id}-{uuid.uuid4().hex}{ext}"
        bucket.upload(path, data, {"content-type": mimetypes.guess_type(path)[0] or "image/jpeg", "cache-control": "3600", "upsert": "false"})
        new_url = bucket.get_public_url(path)
    except Exception:
        return "Could not upload the photo right now. Please try again."
    con = db(); con.execute("UPDATE customers SET avatar_url=? WHERE id=?", (new_url, customer_id)); con.commit(); con.close()
    _drop_avatar_file(old_url); return None

def remove_avatar(customer_id, old_url):
    con = db(); con.execute("UPDATE customers SET avatar_url=NULL WHERE id=?", (customer_id,)); con.commit(); con.close()
    _drop_avatar_file(old_url)

def avatar_html(u, size=46, fs=19):
    """Round profile picture, or the customer's initial when there is no photo."""
    if u["avatar"]:
        return f'<img src="{esc(u["avatar"])}" alt="" style="width:{size}px;height:{size}px;border-radius:50%;object-fit:cover;display:block">'
    return f'<span style="width:{size}px;height:{size}px;border-radius:50%;background:#27D17F;color:#05140b;font-weight:700;font-size:{fs}px;display:flex;align-items:center;justify-content:center">{esc(u["name"][:1].upper())}</span>'


def merge_guest_into(customer_id):
    """Moves whatever the visitor put in their cart / wishlist before logging in into their account."""
    owner = f"c{customer_id}"
    con = db()
    con.execute("""INSERT INTO carts(sid,product_id,size,color,qty) SELECT ?,product_id,size,color,qty FROM carts WHERE sid=?
        ON CONFLICT(sid,product_id,size,color) DO UPDATE SET qty=carts.qty+EXCLUDED.qty""", (owner, SID))
    con.execute("DELETE FROM carts WHERE sid=?", (SID,))
    con.execute("INSERT INTO wishlist(sid,product_id) SELECT ?,product_id FROM wishlist WHERE sid=? ON CONFLICT(sid,product_id) DO NOTHING", (owner, SID))
    con.execute("DELETE FROM wishlist WHERE sid=?", (SID,))
    con.commit(); con.close()

EMAIL_RE = r"[^@\s]+@[^@\s]+\.[^@\s]+"


# ---------- password recovery (email code) ----------
def smtp_ready(): return all(_secret(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"))

def send_mail(to, subject, body):
    import smtplib
    from email.message import EmailMessage
    m = EmailMessage(); m["From"] = _secret("SMTP_FROM", _secret("SMTP_USER")); m["To"] = to; m["Subject"] = subject; m.set_content(body)
    host, port = _secret("SMTP_HOST"), int(_secret("SMTP_PORT", "587"))
    s = smtplib.SMTP_SSL(host, port, timeout=15) if port == 465 else smtplib.SMTP(host, port, timeout=15)
    try:
        if port != 465: s.starttls()
        s.login(_secret("SMTP_USER"), _secret("SMTP_PASSWORD")); s.send_message(m)
    finally:
        try: s.quit()
        except Exception: pass

def _code_hash(email, code): return hashlib.sha256(f"{email}:{code}".encode()).hexdigest()

def request_reset(email):
    """Emails a 6-digit code. Always returns the same message so nobody can probe which emails have accounts."""
    email = email.strip().lower(); generic = "If an account exists for that email, a 6-digit code has been sent. It is valid for 15 minutes."
    if not re.fullmatch(EMAIL_RE, email): return False, "Enter a valid email address."
    con = db()
    if con.execute("SELECT 1 FROM password_resets WHERE email=? AND sent_at>now()-interval '60 seconds'", (email,)).fetchone():
        con.close(); return False, "A code was just sent. Please wait a minute before asking for another."
    c = con.execute("SELECT name FROM customers WHERE email=?", (email,)).fetchone()
    if c:
        code = f"{_secrets.randbelow(10**6):06d}"
        con.execute("""INSERT INTO password_resets(email,code_hash,expires_at,tries,sent_at) VALUES(?,?,now()+interval '15 minutes',0,now())
            ON CONFLICT(email) DO UPDATE SET code_hash=EXCLUDED.code_hash,expires_at=EXCLUDED.expires_at,tries=0,sent_at=EXCLUDED.sent_at""", (email, _code_hash(email, code)))
        con.commit()
        try: send_mail(email, "Your A SQUARE password reset code", f"Hi {c['name']},\n\nYour A SQUARE password reset code is {code}\nIt is valid for 15 minutes. If you did not ask for this, you can ignore this email.\n\n- A SQUARE")
        except Exception:
            con.close(); return False, "We could not send the email right now. Please contact us and we will reset your password for you."
    con.close(); return True, generic

def confirm_reset(email, code, pw, pw2):
    email = email.strip().lower()
    if len(pw) < 8: return "New password must be at least 8 characters."
    if pw != pw2: return "The two passwords do not match."
    con = db()
    r = con.execute("SELECT code_hash,tries FROM password_resets WHERE email=? AND expires_at>now()", (email,)).fetchone()
    if not r or r["tries"] >= 5: con.close(); return "This code has expired. Please request a new one."
    if not hmac.compare_digest(_code_hash(email, code.strip()), r["code_hash"]):
        con.execute("UPDATE password_resets SET tries=tries+1 WHERE email=?", (email,)); con.commit(); con.close(); return "Incorrect code."
    cid = con.execute("SELECT id FROM customers WHERE email=?", (email,)).fetchone()
    if cid:
        con.execute("UPDATE customers SET password_hash=? WHERE id=?", (hash_pw(pw), cid["id"]))
        con.execute("DELETE FROM auth_sessions WHERE customer_id=?", (cid["id"],))
    con.execute("DELETE FROM password_resets WHERE email=?", (email,)); con.commit(); con.close(); clear_fails("c:" + email)
    return None

def do_login(ident, pw):
    """Returns an error message, or None after starting a session. The caller redirects."""
    ident = ident.strip().lower()
    if not ident or not pw: return "Enter your email (or admin ID) and password."
    if ADMIN_PW and ident == ADMIN_ID.lower():
        if is_locked("admin"): return f"Too many wrong attempts. Try again in {LOCK_MIN} minutes."
        if hmac.compare_digest(pw.encode(), ADMIN_PW.encode()):
            clear_fails("admin"); rotate_sid(); start_session("admin"); st.session_state["_to"] = "admin"; return None
        note_fail("admin"); return "Incorrect ID or password."
    key = "c:" + ident
    if is_locked(key): return f"Too many wrong attempts. Try again in {LOCK_MIN} minutes."
    con = db(); c = con.execute("SELECT id,password_hash FROM customers WHERE email=?", (ident,)).fetchone(); con.close()
    if c and check_pw(pw, c["password_hash"]):
        clear_fails(key); merge_guest_into(c["id"]); rotate_sid(); start_session("customer", c["id"])
        con = db(); con.execute("UPDATE customers SET last_login=? WHERE id=?", (datetime.now().isoformat(), c["id"])); con.commit(); con.close()
        st.session_state["_to"] = "account"; return None
    note_fail(key); return "Incorrect email or password."

def do_signup(name, email, phone, pw, pw2):
    email = email.strip().lower()
    if not name.strip(): return "Enter your name."
    if not re.fullmatch(EMAIL_RE, email): return "Enter a valid email address."
    if phone.strip() and not re.fullmatch(r"[6-9]\d{9}", phone.strip()): return "Enter a valid 10-digit mobile number."
    if len(pw) < 8: return "Password must be at least 8 characters."
    if pw != pw2: return "The two passwords do not match."
    if ADMIN_ID and email == ADMIN_ID.lower(): return "That email can't be used."
    con = db()
    try:
        if con.execute("SELECT 1 FROM customers WHERE email=?", (email,)).fetchone(): con.close(); return "An account with this email already exists. Please log in."
        cid = con.execute("INSERT INTO customers(name,email,phone,password_hash,created_at) VALUES(?,?,?,?,?) RETURNING id",
                          (name.strip(), email, phone.strip(), hash_pw(pw), datetime.now().isoformat())).fetchone()["id"]
        con.commit()
    except Exception:
        con.rollback(); con.close(); return "Could not create the account. Please try again."
    con.close()
    merge_guest_into(cid); rotate_sid(); start_session("customer", cid)
    st.session_state["_to"] = "account"; return None


def cart_rows():
    con = db()
    rows = [dict(r) for r in con.execute("""SELECT c.product_id pid,c.size,c.color,c.qty,p.name,p.price,p.mrp,p.image,p.stock,p.category
        FROM carts c JOIN products p ON p.id=c.product_id WHERE c.sid=? AND p.active=1""", (OWNER,))]
    con.close(); return rows

def cart_count():
    con = db(); n = con.execute("SELECT COALESCE(SUM(qty),0) FROM carts WHERE sid=?", (OWNER,)).fetchone()[0]; con.close(); return n

def wish_ids():
    con = db(); r = {x[0] for x in con.execute("SELECT product_id FROM wishlist WHERE sid=?", (OWNER,))}; con.close(); return r

def apply_coupon(code, subtotal):
    if not code: return 0, False, ""
    con = db(); c = con.execute("SELECT * FROM coupons WHERE code=?", (code.upper().strip(),)).fetchone(); con.close()
    today = date.today().isoformat()
    if not c or not c["active"]: return 0, False, "This coupon code is not valid."
    if c["starts"] and today < c["starts"]: return 0, False, "This coupon is not active yet."
    if c["expires"] and today > c["expires"]: return 0, False, "This coupon has expired."
    if c["usage_limit"] is not None and c["used"] >= c["usage_limit"]: return 0, False, "This coupon has reached its usage limit."
    if subtotal < (c["min_order"] or 0): return 0, False, f"Add items worth {money(c['min_order'])} or more to use this coupon."
    if c["kind"] == "freeship": return 0, True, "Free shipping applied."
    d = subtotal * c["value"] / 100 if c["kind"] == "percent" else c["value"]
    if c["max_discount"]: d = min(d, c["max_discount"])
    return round(min(d, subtotal)), False, f"Coupon {c['code']} applied."

def totals(rows, code):
    sub = sum(r["price"] * r["qty"] for r in rows)
    disc, fs, msg = apply_coupon(code, sub)
    ship = 0 if (sub - disc >= FREE_SHIP_AT or fs or not rows) else SHIP_FEE
    return sub, disc, ship, sub - disc + ship, msg

# ============================ STYLE ============================
SEARCH_ICON = svg_uri('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#F8FAF8" stroke-width="1.8" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>')

CSS = """
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;700&family=Poppins:wght@500;600;700&display=swap');
:root{--bg:#080B09;--bg2:#111713;--green:#27D17F;--red:#ED3545;--text:#F8FAF8;--muted:#9AA69E;--line:#26332B}
.stApp{background:radial-gradient(1200px 500px at 50% 18%,rgba(39,209,127,.10),transparent 60%),#080B09;color:var(--text);font-family:'DM Sans',sans-serif}
[data-testid="stHeader"],[data-testid="stToolbar"],[data-testid="stFooter"]{display:none!important}
.block-container{max-width:1280px;padding:0 1rem 2rem!important}
h1,h2,h3{font-family:'Space Grotesk',sans-serif!important;letter-spacing:-.5px;color:var(--text)}

/* ---- LINKS: kill Streamlit's blue underlined links everywhere, then colour per component ---- */
@M a,@M a:visited,@M a:hover,@M a:active{color:inherit!important;text-decoration:none!important}

/* ---- top bar + header (matches the reference design) ---- */
.topbar{display:flex;justify-content:space-between;gap:12px;padding:10px 0;font-size:13px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.topbar b{color:var(--green)}
@M .topbar .tl a{color:var(--muted)!important;padding:0 8px}
@M .topbar .tl a:hover{color:var(--green)!important}
.hdr{display:flex;align-items:center;gap:22px;padding:14px 0;flex-wrap:wrap;border-bottom:2px solid var(--green)}
.hdr>a>img{height:56px;display:block}
.hdr form{flex:1;min-width:200px;margin:0}
.hdr input{width:100%;background-color:var(--bg2)!important;background-image:url("@SEARCH")!important;background-repeat:no-repeat!important;background-position:18px center!important;background-size:20px!important;
  border:1px solid var(--line);border-radius:999px;padding:13px 20px 13px 50px;color:var(--text);font:inherit;outline:none}
.hdr input:focus{border-color:var(--green)}
.pnav{display:flex;align-items:center;gap:2px;background:var(--bg2);border:1px solid var(--line);border-radius:999px;padding:5px}
.pnav>a,.pnav summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px;padding:9px 16px;border-radius:999px;font-weight:600;font-size:14px;white-space:nowrap}
.pnav summary::-webkit-details-marker{display:none}
.pnav svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round;flex:none}
@M .pnav>a{color:var(--text)!important}
@M .pnav>a.on{background:#0f3a24;color:var(--green)!important}
@M .pnav>a:hover{color:var(--green)!important}
.pnav summary{color:var(--text)}.pnav summary:hover{color:var(--green)}
.dd{position:relative}
.ddm{position:absolute;top:115%;left:0;z-index:99;background:var(--bg2);border:1px solid var(--line);border-radius:14px;padding:8px;min-width:180px;display:flex;flex-direction:column}
@M .ddm a{padding:8px 12px;border-radius:8px;font-size:14px;color:var(--text)!important}
@M .ddm a:hover{background:#0f3a24;color:var(--green)!important}
.icons{display:flex;gap:14px;align-items:center}
.ic{position:relative;display:inline-flex;width:30px;height:30px}
.ic svg{width:28px;height:28px;stroke:#F8FAF8;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.badge{position:absolute;top:-6px;right:-8px;background:var(--red);color:#fff;border-radius:999px;font-size:11px;min-width:18px;height:18px;line-height:18px;text-align:center;font-weight:700}
.cartlink{display:flex;flex-direction:column;align-items:center;font-size:12px;gap:1px;color:var(--text)}
.avatar{width:46px;height:46px;border-radius:50%;border:1px solid var(--line);background:var(--bg2);display:flex;align-items:center;justify-content:center}
.avatar svg{width:22px;height:22px;stroke:#F8FAF8;fill:none;stroke-width:1.8}
.avatar.on{border-color:var(--green);overflow:hidden;padding:0}

/* ---- hero ---- */
.hero{border-radius:20px;border:1px solid var(--line);min-height:380px;padding:56px 6%;display:flex;flex-direction:column;justify-content:center;background-size:cover;background-position:center;background-color:var(--bg2);margin-top:18px}
.hero h1{font-size:clamp(36px,6.5vw,76px);line-height:1;margin:0 0 14px;max-width:760px}
.hero p{color:#cdd6cf;font-size:17px;max-width:480px;margin-bottom:24px}
.cta{display:inline-block;background:var(--green);font-weight:700;padding:13px 26px;border-radius:10px;width:fit-content}
@M .cta{color:#05140b!important}
.cta:hover{background:#53e99c}
@M .cta.ghost{background:transparent;border:1px solid var(--line);color:var(--text)!important}
.sec{font-family:'Space Grotesk';font-size:26px;font-weight:700;margin:34px 0 4px}
.sub{color:var(--muted);font-size:14px;margin-bottom:14px}

/* ---- section head + pills ---- */
.pagehead{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin:34px 0 20px}
.pagehead h2{font-size:clamp(28px,4vw,46px);font-weight:800;margin:0;text-transform:uppercase}
.pagehead h2 span{color:var(--green)}
.rule{display:flex;align-items:center;gap:14px;color:var(--muted);margin-top:6px}.rule i{width:56px;height:2px;background:var(--green)}
.pills{display:flex;gap:10px;flex-wrap:wrap}
.pills a{padding:9px 20px;border:1px solid var(--line);border-radius:999px;background:var(--bg2);font-size:14px;font-weight:500}
@M .pills a{color:var(--text)!important}
@M .pills a.on,@M .pills a:hover{background:var(--green);color:#05140b!important;border-color:var(--green)}

/* ---- category cards ---- */
.catgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}
.cat{position:relative;display:block;aspect-ratio:4/4.6;border:1.5px solid var(--green);border-radius:16px;overflow:hidden;box-shadow:0 0 0 1px rgba(39,209,127,.15);background:var(--bg2)}
.cat .bgimg{position:absolute;inset:0;background-size:cover;background-position:center;transition:transform .35s}
.cat:hover .bgimg{transform:scale(1.04)}
.cat:after{content:"";position:absolute;inset:0;background:linear-gradient(to top,rgba(5,12,8,.92) 0%,rgba(5,12,8,0) 45%)}
@M .cat{color:var(--text)!important}
.cat .cap{position:absolute;left:12px;right:12px;bottom:12px;z-index:2;display:flex;align-items:center;gap:10px;font-weight:700;font-size:16px}
.cat .ci{width:38px;height:38px;flex:none;border:1.5px solid var(--green);border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:17px;background:rgba(8,11,9,.6)}
.cat .ch{margin-left:auto;flex:none;width:28px;height:28px;border:1px solid #cfd8d1;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:16px}

/* ---- trust strip ---- */
.trust{display:grid;grid-template-columns:repeat(4,1fr);margin-top:34px;padding:22px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);background:linear-gradient(115deg,rgba(39,209,127,.16) 0 4%,transparent 4% 8%,rgba(39,209,127,.08) 8% 10%,transparent 10%)}
.trust>div{display:flex;gap:14px;align-items:center;justify-content:center;padding:0 10px;border-left:1px solid var(--line)}.trust>div:first-child{border:0}
.trust .ti{font-size:30px;color:var(--green)}.trust b{display:block;font-size:15px}.trust span{color:var(--muted);font-size:13px}

/* ---- product cards ---- */
.pgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;align-items:start}
.pcard{background:var(--bg2);border:1px solid var(--line);border-radius:14px;padding:10px;position:relative;min-width:0;overflow:hidden}
.pcard .im{display:block;width:100%;aspect-ratio:4/5;overflow:hidden;border-radius:10px;background:#16201a}
.pcard .ph{display:block;width:100%;height:100%;background-size:cover;background-position:center;transition:transform .3s}
.pcard:hover .ph{transform:scale(1.03)}
.pcard .w{position:absolute;top:18px;right:18px;width:34px;height:34px;border-radius:50%;background:rgba(8,11,9,.8);display:flex;align-items:center;justify-content:center;font-size:17px}
@M .pcard .w{color:var(--text)!important}
@M .pcard .w.on{color:var(--red)!important}
.pcard .b{position:absolute;top:18px;left:18px;display:flex;flex-direction:column;gap:4px}
.pill{font-size:10px;font-weight:700;padding:3px 8px;border-radius:5px;background:var(--green);color:#05140b;width:fit-content}
.pill.r{background:var(--red);color:#fff}
.pn{font-weight:600;margin-top:10px;font-size:15px;line-height:1.35;min-height:2.7em;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.pm{color:var(--muted);font-size:12px;margin-top:3px;overflow-wrap:anywhere}
.pp{margin-top:6px;font-weight:700}.pp s{color:#77827a;font-weight:400;font-size:12px;margin-left:6px}.pp em{color:var(--green);font-style:normal;font-size:12px;margin-left:6px}
.oos{color:var(--red);font-size:12px;font-weight:600}

/* ---- product page gallery / cart thumb ---- */
.gmain{aspect-ratio:4/5;border-radius:14px;border:1px solid var(--line);background-size:cover;background-position:center;background-color:var(--bg2)}
.gth{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:8px}
.gth i{display:block;aspect-ratio:1;border-radius:10px;border:1px solid var(--line);background-size:cover;background-position:center;background-color:var(--bg2)}
.cth{width:90px;height:112px;border-radius:10px;border:1px solid var(--line);background-size:cover;background-position:center;background-color:var(--bg2)}

/* ---- generic ---- */
div.stButton>button,div.stFormSubmitButton>button{background:var(--green);color:#05140b;border:0;border-radius:10px;font-weight:700;min-height:44px}
div.stButton>button:hover{background:#53e99c;color:#05140b}
div.stButton>button:disabled{background:#1b261f;color:#5b685f}
input,textarea,[data-baseweb="select"]>div{background-color:var(--bg2)!important;color:var(--text)!important;border-color:var(--line)!important}
[data-testid="stMetric"]{background:var(--bg2);padding:14px;border:1px solid var(--line);border-radius:10px}
.box{background:var(--bg2);border:1px solid var(--line);border-radius:14px;padding:16px}
@M .box a{color:var(--green)!important}
.foot{border-top:1px solid var(--line);margin-top:48px;padding:28px 0;color:var(--muted);font-size:13px;display:flex;gap:24px;flex-wrap:wrap;justify-content:space-between}
.foot img{height:40px}
@M .foot a{color:var(--muted)!important}
@M .foot a:hover{color:var(--green)!important}
/* ---- social icons, contact cards, about ---- */
.socs{display:flex;gap:10px;flex-wrap:wrap}
.soc{width:44px;height:44px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;flex:none;transition:transform .15s}
.soc svg{width:22px;height:22px}
.soc:hover{transform:translateY(-2px)}
@M .soc{color:#fff!important}
.soc.ig{background:linear-gradient(45deg,#f9ce34,#ee2a7b 55%,#6228d7)}.soc.fb{background:#1877F2}.soc.wa{background:#25D366}
.soc.ph{background:#0f3a24}.soc.ph svg,.soc.ml svg,.soc.pn2 svg{stroke:#27D17F}.soc.ml{background:#0f3a24}.soc.pn2{background:#0f3a24}
.ccards{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:16px;margin-top:6px}
.ccard{background:var(--bg2);border:1px solid var(--line);border-radius:16px;padding:20px;display:flex;gap:16px;align-items:flex-start}
.ccard .soc{width:52px;height:52px}.ccard .soc svg{width:26px;height:26px}
.ccard h4{margin:0 0 2px;font-size:17px}.ccard p{margin:0 0 12px;color:var(--muted);font-size:14px;word-break:break-word}
.cta.sm{padding:9px 18px;font-size:14px}
@M .cta.wa{background:#25D366;color:#06260f!important}
.fr{display:flex;flex-direction:column;align-items:flex-end;gap:12px}
.abhero{border:1px solid var(--line);border-radius:20px;padding:44px 6%;margin-top:18px;background:linear-gradient(100deg,rgba(39,209,127,.14),rgba(8,11,9,0) 70%),var(--bg2)}
.abhero h1{font-size:clamp(32px,5vw,58px);line-height:1.05;margin:0 0 12px}.abhero h1 span{color:var(--green)}
.abhero p{color:#cdd6cf;font-size:17px;line-height:1.7;max-width:760px;margin:0 0 14px}
.vals{display:grid;grid-template-columns:repeat(4,1fr);gap:16px}
.val{background:var(--bg2);border:1px solid var(--line);border-radius:16px;padding:22px}
.val .vi{font-size:28px}.val b{display:block;margin:10px 0 6px;font-size:17px}.val span{color:var(--muted);font-size:14px;line-height:1.5}
@media(max-width:900px){.vals{grid-template-columns:repeat(2,1fr)}.fr{align-items:flex-start}}
@media(max-width:600px){.vals{grid-template-columns:1fr}}
.ship{height:8px;background:var(--line);border-radius:9px;overflow:hidden;margin:6px 0}.ship i{display:block;height:100%;background:var(--green)}

@media(max-width:900px){.pnav{order:5;width:100%;overflow-x:auto}.catgrid{grid-template-columns:repeat(3,1fr)}.pgrid{grid-template-columns:repeat(3,minmax(0,1fr))}.trust{grid-template-columns:repeat(2,1fr);row-gap:18px}.trust>div:nth-child(3){border:0}}
@media(max-width:600px){.catgrid{grid-template-columns:repeat(2,1fr);gap:12px}.pgrid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.cat .cap{font-size:14px;gap:8px}.cat .ci{width:34px;height:34px;font-size:15px}.cat .ch{display:none}.hero{padding:36px 6%;min-height:300px}.hdr{gap:12px}.hdr>a>img{height:44px}.hdr form{order:4;flex:1 1 100%;min-width:0}.icons{margin-left:auto;gap:10px}.block-container{padding-left:.75rem!important;padding-right:.75rem!important}.stDataFrame{max-width:100%;overflow-x:auto}}
"""
CSS += """
/* ===== READABILITY FIXES ===== */
.stApp label,.stApp [data-testid="stWidgetLabel"],.stApp [data-testid="stWidgetLabel"] p,.stApp [data-testid="stWidgetLabel"] label{color:#F8FAF8!important;opacity:1!important;font-weight:500}
.stApp [data-testid="stRadio"] label p,.stApp [data-testid="stRadio"] label div,.stApp [data-testid="stCheckbox"] label p,.stApp [data-testid="stCheckbox"] label span{color:#F8FAF8!important;opacity:1!important}
.stApp [data-testid="stCaptionContainer"],.stApp [data-testid="stCaptionContainer"] p{color:#B7C2BB!important;opacity:1!important}
.stApp input::placeholder,.stApp textarea::placeholder{color:#7f8b83!important;opacity:1!important}
.stApp input:disabled{-webkit-text-fill-color:#B7C2BB!important}

/* tabs */
.stApp [data-testid="stTabs"] button[role="tab"] p{color:#D5DDD7!important;font-weight:600;opacity:1!important}
.stApp [data-testid="stTabs"] button[role="tab"]:hover p{color:#27D17F!important}
.stApp [data-testid="stTabs"] button[role="tab"][aria-selected="true"] p{color:#27D17F!important}
.stApp [data-baseweb="tab-highlight"]{background-color:#27D17F!important}
.stApp [data-baseweb="tab-border"]{background-color:#26332B!important}

/* admin overview metric cards */
.stApp [data-testid="stMetric"]{background:#111713!important;border:1px solid #27D17F!important;border-radius:14px;padding:18px 20px}
.stApp [data-testid="stMetricLabel"],.stApp [data-testid="stMetricLabel"] *{color:#D5DDD7!important;opacity:1!important;font-size:15px!important;font-weight:600}
.stApp [data-testid="stMetricValue"],.stApp [data-testid="stMetricValue"] *{color:#27D17F!important;opacity:1!important;font-weight:700!important;font-size:40px!important}

/* expanders */
.stApp [data-testid="stExpander"] details{background:#111713!important;border:1px solid #26332B!important;border-radius:12px}
.stApp [data-testid="stExpander"] summary{background:#111713!important;color:#F8FAF8!important;border-radius:12px}
.stApp [data-testid="stExpander"] summary p,.stApp [data-testid="stExpander"] summary span{color:#F8FAF8!important;opacity:1!important}
.stApp [data-testid="stExpander"] summary svg{fill:#F8FAF8!important;color:#F8FAF8!important}
.stApp [data-testid="stExpander"] summary:hover{background:#0f3a24!important}
.stApp [data-testid="stExpander"] summary:hover p{color:#27D17F!important}

/* forms, dropdowns, number steppers, uploader */
.stApp [data-testid="stForm"]{border:1px solid #26332B!important;border-radius:14px;background:#0d130f}
.stApp [data-baseweb="select"] *{color:#F8FAF8!important}
.stApp [data-baseweb="tag"]{background:#0f3a24!important}
[data-baseweb="popover"] ul,[data-baseweb="popover"] li,[data-baseweb="menu"]{background:#111713!important;color:#F8FAF8!important}
[data-baseweb="popover"] li:hover{background:#0f3a24!important}
.stApp [data-testid="stNumberInput"] button{background:#111713!important;color:#F8FAF8!important;border-color:#26332B!important}
.stApp [data-testid="stFileUploaderDropzone"]{background:#111713!important;border:1px dashed #3a4a40!important}
.stApp [data-testid="stFileUploaderDropzone"] *{color:#D5DDD7!important}
.stApp [data-testid="stFileUploaderDropzone"] button{background:#27D17F!important;color:#05140b!important}

/* ---- my orders ---- */
.ohd{margin:4px 0 12px}.oid{font-size:19px;font-weight:700}.odt{color:#B7C2BB;font-size:13px;margin-top:2px}
.oban{border-radius:16px;padding:20px 22px;background:linear-gradient(100deg,#0f3a24,#16834f);margin-bottom:14px}.oban.bad{background:linear-gradient(100deg,#4a1218,#a4262f)}
.oban b{display:block;font-size:24px;font-weight:700}.oban>span{color:#e4f6ec;font-size:14px}
.ost{display:flex;margin-top:18px}.ostep{flex:1;text-align:center;position:relative;font-size:11px;color:#bfe3cf}
.ostep i{display:block;width:14px;height:14px;border-radius:50%;background:#0b2a1a;border:2px solid #bfe3cf;margin:0 auto 6px;position:relative;z-index:1}
.ostep:not(:first-child):before{content:"";position:absolute;top:6px;left:-50%;width:100%;height:2px;background:#4b8a68}
.ostep.done i{background:#27D17F;border-color:#fff}.ostep.done:not(:first-child):before{background:#fff}.ostep.done{color:#fff;font-weight:600}
.ocard{background:#111713;border:1px solid #26332B;border-radius:14px;padding:6px 16px;margin-bottom:6px}
.oi{display:flex;gap:14px;align-items:center;padding:12px 0;border-bottom:1px solid #1c2720}.oi:last-child{border:0}
.oth{width:68px;height:84px;flex:none;border-radius:10px;border:1px solid #26332B;background-size:cover;background-position:center;background-color:#16201a}
.om{flex:1;min-width:0}.on{font-weight:600;font-size:15px}.osz{color:#B7C2BB;font-size:13px;margin-top:4px}
.op{font-weight:700;text-align:right;white-space:nowrap}.op s{display:block;color:#77827a;font-weight:400;font-size:12px}
.osec{font-family:'Space Grotesk';font-size:19px;font-weight:700;margin:18px 0 8px}
.orow{display:flex;gap:12px;align-items:flex-start;padding:12px 0;border-bottom:1px solid #1c2720;font-size:14px}.orow:last-child{border:0}
.orow b{white-space:nowrap}.orow>span:last-child{color:#B7C2BB;flex:1;word-break:break-word}.oi2{width:22px;text-align:center}
.pr{display:flex;justify-content:space-between;padding:9px 0;font-size:14px;color:#D5DDD7}.pr.t{border-top:1px dashed #3a4a40;margin-top:4px;font-weight:700;font-size:16px;color:#F8FAF8}
@media(max-width:600px){.ostep span{font-size:9px}.orow{flex-wrap:wrap}}

/* delete button = red */
[class*="st-key-del"] button{background:#ED3545!important;color:#fff!important}
[class*="st-key-del"] button:hover{background:#ff5463!important}
[class*="st-key-del"] button:disabled{background:#3a1d21!important;color:#8a6a6e!important}
"""
CSS += """
/* ===================== ANIMATIONS ===================== */
@keyframes fadeUp{from{opacity:0;translate:0 26px}to{opacity:1;translate:0 0}}
@keyframes rise{from{opacity:0;translate:0 30px;scale:.97}to{opacity:1;translate:0 0;scale:1}}
@keyframes kenburns{0%{transform:scale(1.02) translate3d(0,0,0)}100%{transform:scale(1.15) translate3d(-3%,-2%,0)}}
@keyframes sweep{0%,45%{transform:translateX(-130%) skewX(-18deg)}100%{transform:translateX(420%) skewX(-18deg)}}
@keyframes glow{0%,100%{box-shadow:0 0 0 0 rgba(39,209,127,.5)}50%{box-shadow:0 0 0 14px rgba(39,209,127,0)}}
@keyframes run{to{transform:translateX(-50%)}}
@keyframes badgePop{0%{transform:scale(0)}70%{transform:scale(1.25)}100%{transform:scale(1)}}
@keyframes beat{0%,100%{transform:scale(1)}50%{transform:scale(1.18)}}

/* ---- hero: slowly drifting image, light sweep, text entrance, glowing button ---- */
.hero{position:relative;overflow:hidden;isolation:isolate}
.hero .herobg{position:absolute;inset:-6%;z-index:-2;background-size:cover;background-position:center;animation:kenburns 24s ease-in-out infinite alternate;will-change:transform}
.hero:before{content:"";position:absolute;inset:0;z-index:-1;background:linear-gradient(100deg,rgba(8,11,9,.95),rgba(8,11,9,.35))}
.hero:after{content:"";position:absolute;top:0;bottom:0;left:0;width:30%;z-index:1;pointer-events:none;background:linear-gradient(100deg,transparent,rgba(39,209,127,.13),transparent);animation:sweep 8s ease-in-out infinite}
.herotx{position:relative;z-index:2}
.hero h1{animation:fadeUp .9s cubic-bezier(.2,.7,.2,1) both}
.hero p{animation:fadeUp .9s .15s cubic-bezier(.2,.7,.2,1) both}
.hero .cta{animation:fadeUp .9s .3s cubic-bezier(.2,.7,.2,1) both,glow 2.4s 1.4s infinite}

/* ---- running product strip ---- */
.strip{position:relative;overflow:hidden;margin-top:18px;padding:6px 0;-webkit-mask-image:linear-gradient(90deg,transparent,#000 6%,#000 94%,transparent);mask-image:linear-gradient(90deg,transparent,#000 6%,#000 94%,transparent)}
.strip .tk{display:flex;width:max-content;animation:run 45s linear infinite}
.strip:hover .tk{animation-play-state:paused}
.strip .tg{display:flex;gap:14px;padding-right:14px}
.strip .rn{width:130px;flex:none;display:block;transition:transform .25s}
.strip .rn:hover{transform:translateY(-5px)}
.strip .rim{display:block;aspect-ratio:4/5;border-radius:12px;border:1px solid var(--line);background-size:cover;background-position:center;background-color:#16201a;transition:border-color .25s,box-shadow .25s}
.strip .rn:hover .rim{border-color:var(--green);box-shadow:0 10px 24px rgba(39,209,127,.2)}
.strip .rn b{display:block;margin-top:6px;font-size:12px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.strip .rn em{font-style:normal;color:var(--green);font-size:12px;font-weight:700}
@M .strip a{color:var(--text)!important}

/* ---- scroll reveal (pure CSS: plays as items scroll into view) ---- */
.pcard,.cat,.val,.ccard,.trust>div,.sec,.pagehead{animation:rise .6s cubic-bezier(.2,.7,.2,1) both}
@supports not (animation-timeline:view()){
  .pgrid .pcard:nth-child(4n+2),.catgrid .cat:nth-child(4n+2){animation-delay:.07s}
  .pgrid .pcard:nth-child(4n+3),.catgrid .cat:nth-child(4n+3){animation-delay:.14s}
  .pgrid .pcard:nth-child(4n+4),.catgrid .cat:nth-child(4n+4){animation-delay:.21s}
}
@supports (animation-timeline:view()){
  .pcard,.cat,.val,.ccard,.trust>div,.sec,.pagehead{animation:rise linear both;animation-timeline:view();animation-range:entry 0% entry 60%}
}

/* ---- hover / press interactions ---- */
.pcard,.cat{transition:transform .3s cubic-bezier(.2,.7,.2,1),box-shadow .3s,border-color .3s}
.pcard:hover{transform:translateY(-6px);box-shadow:0 16px 34px rgba(39,209,127,.16);border-color:#2f6a4a}
.cat:hover{transform:translateY(-6px);box-shadow:0 18px 40px rgba(39,209,127,.24)}
.cat .ch{transition:transform .25s,background .25s,color .25s,border-color .25s}
.cat:hover .ch{transform:translateX(4px);background:var(--green);color:#05140b;border-color:var(--green)}
.pcard .w{transition:transform .2s,background .2s}.pcard .w:hover{transform:scale(1.18)}.pcard .w.on{animation:beat 1.8s ease-in-out infinite}
.hdr>a>img{transition:transform .3s}.hdr>a>img:hover{transform:scale(1.05)}
.ic svg{transition:transform .25s}.ic:hover svg,.cartlink:hover .ic svg{transform:scale(1.14) rotate(-6deg)}
.avatar{transition:transform .25s,border-color .25s}.avatar:hover{transform:scale(1.08);border-color:var(--green)}
.badge{animation:badgePop .5s cubic-bezier(.3,1.5,.5,1) both}
.pnav>a{transition:transform .2s,color .2s}.pnav>a:hover{transform:translateY(-1px)}
.cta{transition:transform .2s,box-shadow .2s,background .2s}.cta:hover{transform:translateY(-2px);box-shadow:0 10px 24px rgba(39,209,127,.35)}.cta:active{transform:scale(.97)}
div.stButton>button,div.stFormSubmitButton>button{transition:transform .15s,box-shadow .2s,background .2s}
div.stButton>button:hover,div.stFormSubmitButton>button:hover{transform:translateY(-1px);box-shadow:0 8px 20px rgba(39,209,127,.28)}
div.stButton>button:active,div.stFormSubmitButton>button:active{transform:scale(.97)}
.val,.ccard{transition:transform .3s,border-color .3s,box-shadow .3s}
.val:hover,.ccard:hover{transform:translateY(-4px);border-color:#2f6a4a;box-shadow:0 14px 30px rgba(39,209,127,.12)}
.soc{transition:transform .2s}

/* ---- add to cart: flying product + pop-up ---- */
.sqchip{position:fixed;z-index:999998;width:64px;height:64px;border-radius:50%;background-size:cover;background-position:center;background-color:#27D17F;border:2px solid #27D17F;box-shadow:0 10px 30px rgba(39,209,127,.5);pointer-events:none}
.sqtoast{position:fixed;left:50%;bottom:28px;transform:translate(-50%,30px);opacity:0;pointer-events:none;z-index:999999;display:flex;align-items:center;gap:12px;background:#0f1a15;border:1px solid #27D17F;border-radius:16px;padding:12px 14px 12px 12px;box-shadow:0 18px 50px rgba(0,0,0,.55),0 0 0 4px rgba(39,209,127,.12);color:#F8FAF8;font:600 14px 'DM Sans',Arial,sans-serif;max-width:92vw;transition:transform .45s cubic-bezier(.2,1.25,.3,1),opacity .3s}
.sqtoast.on{transform:translate(-50%,0);opacity:1;pointer-events:auto}
.sqtoast .tic{flex:none;width:38px;height:38px;border-radius:50%;background:#27D17F;display:flex;align-items:center;justify-content:center}
.sqtoast .tic svg{width:20px;height:20px;stroke:#05140b;fill:none;stroke-width:2.4;stroke-linecap:round;stroke-linejoin:round}
.sqtoast small{display:block;color:#9AA69E;font-weight:500;font-size:12px;max-width:210px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sqtoast a{margin-left:6px;background:#27D17F;color:#05140b!important;padding:9px 14px;border-radius:10px;font-weight:700;text-decoration:none!important;white-space:nowrap}
.sqtoast a:hover{background:#53e99c}

/* respect people who turn motion off in their system settings */
@media (prefers-reduced-motion:reduce){
  .hero .herobg,.hero:after,.hero h1,.hero p,.hero .cta,.strip .tk,.pcard,.cat,.val,.ccard,.trust>div,.sec,.pagehead,.badge,.pcard .w.on{animation:none!important}
}
"""
CSS = CSS.replace("@M ", '.stApp [data-testid="stMarkdownContainer"] ').replace("@SEARCH", SEARCH_ICON)
st.markdown(f"<style>{CSS}</style>", unsafe_allow_html=True)

# ============================ ROUTING / ACTIONS ============================
page = qp.get("p", "home")
catalog = load_catalog()
by_id = {p["id"]: p for p in catalog}

if "wish" in qp:
    try:
        pid = int(qp["wish"]); con = db()
        if con.execute("SELECT 1 FROM wishlist WHERE sid=? AND product_id=?", (OWNER, pid)).fetchone():
            con.execute("DELETE FROM wishlist WHERE sid=? AND product_id=?", (OWNER, pid))
        elif pid in by_id:
            con.execute("INSERT INTO wishlist VALUES(?,?)", (OWNER, pid))
        con.commit(); con.close()
    except ValueError: pass
    del qp["wish"]

def go(p, **kw):
    for k in list(qp.keys()):
        if k != "sid": del qp[k]
    qp["p"] = p
    for k, v in kw.items(): qp[k] = str(v)
    st.rerun()

# ============================ HEADER ============================
logo = read_asset("logo_dark.svg", LOGO_SVG_FALLBACK)
logo_uri = svg_uri(logo)

def I(body): return f'<svg viewBox="0 0 24 24">{body}</svg>'
ICO = {
    "home": I('<path d="M3 11l9-8 9 8"/><path d="M5 10v10h5v-6h4v6h5V10"/>'),
    "shop": I('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>'),
    "offers": I('<path d="M3 12V4h8l10 10-8 8z"/><circle cx="7.500" cy="8.500" r="1.200"/>'),
    "about": I('<circle cx="12" cy="12" r="9"/><path d="M12 11v6"/><circle cx="12" cy="7.500" r=".6"/>'),
    "contact": I('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>'),
    "chev": I('<path d="M6 9l6 6 6-6"/>'),
    "heart": I('<path d="M12 21s-8-5.200-8-11a4.600 4.600 0 0 1 8-3 4.600 4.600 0 0 1 8 3c0 5.800-8 11-8 11z"/>'),
    "cart": I('<path d="M2 3h3l2.500 12h11L21 7H6"/><circle cx="9" cy="20" r="1.500"/><circle cx="18" cy="20" r="1.500"/>'),
    "user": I('<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4.400 3.600-7 8-7s8 2.600 8 7"/>'),
}
SHOP_LINKS = [("Men", {"g": "Men"}), ("Women", {"g": "Women"}), ("Unisex", {"g": "Unisex"}), ("Accessories", {"cat": "Accessories"}), ("Activewear", {"cat": "Activewear"}),
              ("New Arrivals", {"new": 1}), ("Best Sellers", {"best": 1}), ("Sale", {"sale": 1}), ("All products", {})]
dd = "".join(f'<a target="_self" href="{url(p="shop", **kw)}">{l}</a>' for l, kw in SHOP_LINKS)
def nav(label, key, href, on):
    return f'<a target="_self" class="{"on" if on else ""}" href="{href}">{ICO[key]}{label}</a>'
st.markdown(f"""<div class="topbar"><div>🔥 {esc(content("announce"))}</div>
<div class="tl"><a target="_self" href="{url(p='track')}">Track Order</a>|<a target="_self" href="{url(p='contact')}">Help</a>|<a target="_self" href="{url(p='contact')}">Contact</a></div></div>
<div class="hdr"><a target="_self" href="{url(p='home')}"><img src="{logo_uri}" alt="A SQUARE"></a>
<nav class="pnav">{nav("Home", "home", url(p="home"), page == "home")}
<details class="dd"><summary>{ICO["shop"]}Shop{ICO["chev"]}</summary><div class="ddm">{dd}</div></details>
{nav("Offers", "offers", url(p="shop", sale=1), False)}{nav("About", "about", url(p="about"), page == "about")}{nav("Contact", "contact", url(p="contact"), page == "contact")}</nav>
<form method="get" target="_self"><input type="hidden" name="sid" value="{SID}"><input type="hidden" name="p" value="shop">
<input name="q" type="text" autocomplete="off" placeholder="Search for your style…" aria-label="Search"></form>
<div class="icons"><a target="_self" class="ic" href="{url(p='wishlist')}" title="Wishlist">{ICO["heart"]}<span class="badge">{len(wish_ids())}</span></a>
<a target="_self" class="cartlink" href="{url(p='cart')}" title="Cart" aria-label="Cart"><span class="ic">{ICO["cart"]}<span class="badge">{cart_count()}</span></span></a>
<a target="_self" class="avatar{' on' if USER else ''}" href="{url(p='account')}" title="{'My account' if USER else 'Log in / Sign up'}">{avatar_html(USER) if USER else ICO["user"]}</a></div></div>""", unsafe_allow_html=True)

# ---- live search suggestions: only appear after typing, only for names containing the text ----
SEARCH_JS = r"""<script>
function sqMain(){
  var box=null, items=[], active=-1, inp=null;
  function css(el,o){for(var k in o){el.style[k]=o[k];}}
  function norm(s){return (s||"").toLowerCase();}
  function find(q){
    var words=norm(q).split(/\s+/).filter(Boolean);
    if(!words.length){return [];}
    return (window.__sqProducts||[]).filter(function(p){
      var n=norm(p.name);
      return words.every(function(w){return n.indexOf(w)>-1;});
    }).slice(0,6);
  }
  function openUrl(p){
    var s=inp&&inp.form?inp.form.querySelector("input[name=sid]"):null;
    location.href="?sid="+encodeURIComponent(s?s.value:"")+"&p=product&id="+encodeURIComponent(p.id);
  }
  function place(){
    if(!box||!inp){return;}
    var r=inp.getBoundingClientRect();
    css(box,{left:r.left+"px",top:(r.bottom+6)+"px",width:r.width+"px"});
  }
  function hide(){items=[];active=-1;if(box){box.style.display="none";}}
  function paint(){
    if(!box){return;}
    for(var i=0;i<box.children.length;i++){
      box.children[i].style.background=(i===active)?"#0f3a24":"transparent";
    }
  }
  function render(){
    if(!box){
      box=document.createElement("div");
      css(box,{position:"fixed",zIndex:"999999",background:"var(--bg2,#0f1a15)",border:"1px solid var(--line,#1f3a2d)",borderRadius:"16px",padding:"6px",boxShadow:"0 12px 30px rgba(0,0,0,.45)",display:"none"});
      document.body.appendChild(box);
    }
    box.innerHTML="";
    if(!items.length){box.style.display="none";return;}
    items.forEach(function(p,i){
      var d=document.createElement("div");
      d.textContent=p.name;
      css(d,{padding:"10px 14px",borderRadius:"10px",cursor:"pointer",color:"var(--text,#fff)",fontSize:"14px"});
      d.addEventListener("mousedown",function(e){e.preventDefault();openUrl(p);});
      d.addEventListener("mouseenter",function(){active=i;paint();});
      box.appendChild(d);
    });
    place();box.style.display="block";paint();
  }
  function bind(){
    var el=document.querySelector(".hdr input[name=q]");
    if(!el||el.__sq){return;}
    el.__sq=true;inp=el;
    if(!el.value&&window.__sqQ){el.value=window.__sqQ;}
    el.setAttribute("autocomplete","off");el.removeAttribute("list");
    el.addEventListener("input",function(){inp=el;items=find(el.value);active=-1;render();});
    el.addEventListener("keydown",function(e){
      if(e.key==="ArrowDown"&&items.length){e.preventDefault();active=(active+1)%items.length;paint();}
      else if(e.key==="ArrowUp"&&items.length){e.preventDefault();active=active<=0?items.length-1:active-1;paint();}
      else if(e.key==="Escape"){hide();}
      else if(e.key==="Enter"){
        inp=el;
        var q=norm(el.value).trim();
        if(!q){return;}
        var m=find(el.value), pick=null;
        if(active>=0&&items[active]){pick=items[active];}
        else{
          var exact=m.filter(function(x){return norm(x.name)===q;});
          pick=exact.length?exact[0]:(m.length===1?m[0]:null);
        }
        if(pick){e.preventDefault();openUrl(pick);}
      }
    });
    el.addEventListener("blur",function(){setTimeout(hide,150);});
  }
  document.addEventListener("scroll",place,true);
  window.addEventListener("resize",place);
  setInterval(bind,400);bind();
}
(function(){
  try{
    var P=window.parent;
    P.__sqProducts=__PRODUCTS__;
    P.__sqQ=__QUERY__;
    if(P.__sqInit){return;}
    P.__sqInit=true;
    var s=P.document.createElement("script");
    s.textContent="("+sqMain.toString()+")();";
    P.document.head.appendChild(s);
  }catch(e){}
})();
</script>"""
_sq_data = json.dumps([{"id": p["id"], "name": p["name"]} for p in catalog]).replace("</", "<\\/")
_sq_q = json.dumps(qp.get("q", "")).replace("</", "<\\/")
components.html(SEARCH_JS.replace("__PRODUCTS__", _sq_data).replace("__QUERY__", _sq_q), height=0)

# ============================ COMPONENTS ============================
def card(p, wl):
    badges = ("<span class='pill'>NEW</span>" if p["is_new"] else "") + ("<span class='pill r'>BESTSELLER</span>" if p["is_best"] else "")
    stock = "<span class='oos'>Out of stock</span>" if p["stock"] <= 0 else ("<span class='oos'>Only few left</span>" if p["stock"] < 8 else "")
    d = f"<em>{p['disc']}% OFF</em>" if p["disc"] else ""
    keep = {k: v for k, v in qp.items() if k not in ("sid", "p", "wish")}
    return f"""<div class="pcard"><a target="_self" class="im" href="{url(p='product', id=p['id'])}"><span class="ph" role="img" aria-label="{esc(p['name'])}" style="{bg(p['images_l'][0])}"></span></a>
<div class="b">{badges}</div><a target="_self" class="w {'on' if p['id'] in wl else ''}" href="{url(p=page, wish=p['id'], **keep)}" aria-label="Toggle wishlist">{'♥' if p['id'] in wl else '♡'}</a>
<div class="pn">{esc(p['name'])}</div><div class="pm">{esc(p['category'])} · {' / '.join(p['colors_l'][:3])} · {' '.join(p['sizes_l'][:5])}</div>
<div class="pp">{money(p['price'])}<s>{money(p['mrp'])}</s>{d}</div>{stock}</div>"""

def grid(items):
    if not items:
        st.markdown("<div class='box'>No products match. Try removing a filter or searching for a different keyword such as <b>tee</b> or <b>hoodie</b>.</div>", unsafe_allow_html=True); return
    wl = wish_ids()
    st.markdown('<div class="pgrid">' + "".join(card(p, wl) for p in items) + "</div>", unsafe_allow_html=True)

def section(title, sub=""):
    st.markdown(f'<div class="sec">{title}</div><div class="sub">{sub}</div>', unsafe_allow_html=True)


# ============================ ORDER CARD ============================
STEPS = ["Order Placed", "Confirmed", "Packed", "Shipped", "Out for Delivery", "Delivered"]
STATUS_NOTE = {"Order Placed": "We have received your order", "Confirmed": "Your order is confirmed", "Processing": "We are getting your order ready",
               "Packed": "Your order is packed", "Shipped": "Your order is on the way", "Out for Delivery": "Arriving today",
               "Delivered": "Delivered. Thank you for shopping with us", "Cancelled": "This order was cancelled",
               "Return Requested": "Your return request is being reviewed", "Returned / Refunded": "Returned / refunded"}

def order_items(o):
    its = o["items"]
    if isinstance(its, str):
        try: its = json.loads(its)
        except Exception: its = []
    return its or []

def order_html(o):
    status = o["status"] or "Order Placed"; bad = status in ("Cancelled", "Returned / Refunded")
    idx = STEPS.index(status) if status in STEPS else (1 if status == "Processing" else -1)
    stepper = "" if bad or idx < 0 else '<div class="ost">' + "".join(
        f'<div class="ostep{" done" if i <= idx else ""}"><i></i><span>{s.replace("Out for Delivery", "Out for delivery").replace("Order Placed", "Placed")}</span></div>' for i, s in enumerate(STEPS)) + "</div>"
    banner = f'<div class="oban{" bad" if bad else ""}"><b>{esc(status)}</b><span>{esc(STATUS_NOTE.get(status, ""))}</span>{stepper}</div>'
    rows = ""
    for it in order_items(o):
        q = int(it.get("qty", 1) or 1); pr = float(it.get("price", 0) or 0); mr = float(it.get("mrp", 0) or 0)
        was = f"<s>{money(mr * q)}</s>" if mr > pr else ""
        rows += (f'<div class="oi"><div class="oth" style="{bg(it.get("image"))}"></div><div class="om"><div class="on">{esc(it.get("name", ""))}</div>'
                 f'<div class="osz">Size {esc(it.get("size", ""))} · {esc(it.get("color", ""))} · Qty {q}</div></div><div class="op">{money(pr * q)}{was}</div></div>')
    sub, dis, ship, tot = (float(o.get(k) or 0) for k in ("subtotal", "discount", "shipping", "total"))
    price = (f'<div class="pr"><span>Subtotal</span><span>{money(sub)}</span></div>' + (f'<div class="pr"><span>Discount</span><span>−{money(dis)}</span></div>' if dis else "")
             + f'<div class="pr"><span>Shipping</span><span>{"FREE" if ship == 0 else money(ship)}</span></div><div class="pr t"><span>Total</span><span>{money(tot)}</span></div>')
    return (f'<div class="ohd"><div class="oid">Order #{esc(o["id"])}</div><div class="odt">Placed on {esc(o["created_at"])}</div></div>{banner}'
            f'<div class="ocard">{rows}</div><div class="osec">Delivery details</div>'
            f'<div class="ocard"><div class="orow"><span class="oi2">🏠</span><b>Address:</b><span>{esc(o["address"])}</span></div>'
            f'<div class="orow"><span class="oi2">👤</span><b>{esc(o["customer"])}</b><span>{esc(o["phone"])}</span></div></div>'
            f'<div class="osec">Payment</div><div class="ocard"><div class="orow"><span class="oi2">💳</span><b>Payment:</b><span>{esc(o["payment"])} · {esc(o["payment_status"])}</span></div></div>'
            f'<div class="osec">Price details</div><div class="ocard">{price}</div>')


# ---------------- cancel an order ----------------
CANCELLABLE = ("Order Placed", "Confirmed", "Processing")
CANCEL_REASONS = ["Ordered by mistake", "Found a better price", "Want to change size / colour / address", "Delivery is taking too long", "Changed my mind", "Other"]

def restock(con, o):
    """Puts the items of a cancelled order back into stock and gives the coupon use back."""
    for it in order_items(o):
        if it.get("pid") is not None:
            con.execute("UPDATE products SET stock=stock+? WHERE id=?", (int(it.get("qty", 1) or 1), it["pid"]))
    if o.get("coupon"):
        con.execute("UPDATE coupons SET used=GREATEST(used-1,0) WHERE code=?", (o["coupon"],))

def cancel_order(oid, reason, customer_id=None, phone=None):
    """Cancels an order that has not been packed yet. Returns (ok, message)."""
    con = db()
    try:
        if customer_id is not None: o = con.execute("SELECT * FROM orders WHERE id=? AND customer_id=?", (oid, customer_id)).fetchone()
        else: o = con.execute("SELECT * FROM orders WHERE id=? AND phone=?", (oid, phone)).fetchone()
        if not o: return False, "Order not found."
        if o["status"] not in CANCELLABLE: return False, "This order can no longer be cancelled online. Please contact us."
        paid = o["payment_status"] == "Paid"
        n = con.execute("""UPDATE orders SET status='Cancelled',payment_status=?,cancel_reason=?,cancelled_at=?
            WHERE id=? AND status IN ('Order Placed','Confirmed','Processing')""",
            ("Refund Pending" if paid else "Cancelled", reason, datetime.now().strftime("%d %b %Y, %I:%M %p"), oid)).rowcount
        if n == 0: con.rollback(); return False, "This order can no longer be cancelled online. Please contact us."
        restock(con, o); con.commit(); load_catalog.clear()
        return True, "Your order has been cancelled." + (" We will refund your payment and keep you posted." if paid else " Nothing is due for this order.")
    except Exception:
        con.rollback(); return False, "Could not cancel the order right now. Please try again or contact us."
    finally:
        con.close()

def cancel_ui(o, customer_id=None, phone=None):
    st_ = o["status"]
    if st_ in CANCELLABLE:
        k = "cx_" + str(o["id"])
        st.markdown("**Need to cancel this order?**")
        reason = st.selectbox("Reason for cancelling", CANCEL_REASONS, key=k + "r")
        sure = st.checkbox("Yes, I want to cancel this order", key=k + "c")
        if st.button("CANCEL ORDER", disabled=not sure, key="delord_" + str(o["id"])):
            ok, msg = cancel_order(o["id"], reason, customer_id, phone)
            if ok: st.session_state["flash"] = msg; st.rerun()
            else: st.error(msg)
    elif st_ == "Cancelled":
        st.caption("This order was cancelled" + (f" ({o['cancel_reason']})" if o.get("cancel_reason") else "") + ".")
    elif st_ in ("Packed", "Shipped", "Out for Delivery"):
        st.caption("This order is already packed or on its way, so it can't be cancelled online. Contact us and we will help.")
    elif st_ == "Delivered":
        st.caption("Need a return or exchange? You can request one within 7 days of delivery. Contact us and we will help.")

# ============================ PAGES ============================
if page == "home":
    st.markdown(f"""<div class="hero"><div class="herobg" style="background-image:url('{esc(img_src(content('hero_image')))}')"></div>
<div class="herotx"><h1>{esc(content('hero_title'))}</h1><p>{esc(content('hero_text'))}</p>
<a target="_self" class="cta" href="{url(p='shop')}">EXPLORE COLLECTION</a></div></div>""", unsafe_allow_html=True)
    # running strip of product photos (only products whose image is a normal web URL, to keep the page light)
    _sp = [p for p in catalog if str(img_src(p["images_l"][0])).startswith("http")]
    if len(_sp) >= 4:
        _it = (_sp * (-(-10 // len(_sp))))[:20]
        _g = "".join(f'<a target="_self" class="rn" href="{url(p="product", id=p["id"])}"><span class="rim" style="{bg(p["images_l"][0])}"></span><b>{esc(p["name"])}</b><em>{money(p["price"])}</em></a>' for p in _it)
        st.markdown(f'<div class="strip"><div class="tk"><div class="tg">{_g}</div><div class="tg">{_g}</div></div></div>', unsafe_allow_html=True)
    U = "https://images.unsplash.com/"
    cats = [("T-Shirts", "photo-1521572163474-6864f9cf17ab", "👕"), ("Hoodies", "photo-1556821840-3a63f95609a7", "🧥"), ("Shirts", "photo-1598033129183-c4f50c736f10", "👔"),
            ("Bottomwear", "photo-1515886657613-9f3515b0c78f", "👖"), ("Jeans", "photo-1542272604-787c3835535d", "👖"), ("Accessories", "photo-1553062407-98eeb64c6a62", "🎒"),
            ("Activewear", "photo-1534438327276-14e5300c3a48", "🏋️")]
    pills = f'<a target="_self" class="on" href="{url(p="shop")}">All</a>' + "".join(f'<a target="_self" href="{url(p="shop", cat=c)}">{c}</a>' for c, _, _ in cats)
    tiles = "".join(
        f'<a target="_self" class="cat" href="{url(p="shop", cat=c)}"><div class="bgimg" role="img" aria-label="{c}" style="{bg(cat_image(c, f"{U}{i}?w=600&h=700&fit=crop"))}"></div>'
        f'<div class="cap"><span class="ci">{ic}</span>{c}<span class="ch">›</span></div></a>' for c, i, ic in cats)
    st.markdown(f"""<div class="pagehead"><div><h2>Shop by <span>category</span></h2><div class="rule"><i></i>Find your next favourite fit.</div></div><div class="pills">{pills}</div></div>
<div class="catgrid">{tiles}</div>""", unsafe_allow_html=True)
    st.markdown(f"""<div class="trust"><div><span class="ti">🚚</span><p style="margin:0"><b>Free Shipping</b><span>On Orders Above {money(FREE_SHIP_AT)}</span></p></div>
<div><span class="ti">🛡</span><p style="margin:0"><b>Cash on Delivery</b><span>Online payments coming soon</span></p></div>
<div><span class="ti">↩</span><p style="margin:0"><b>Easy Returns</b><span>Within 7 Days</span></p></div>
<div><span class="ti">🎧</span><p style="margin:0"><b>Customer Support</b><span>We're here to help</span></p></div></div>""", unsafe_allow_html=True)
    section("Trending now", "The pieces everyone will be talking about."); grid([p for p in catalog if p["featured"]][:HOME_MAX])
    section("New arrivals"); grid([p for p in catalog if p["is_new"]][:HOME_MAX])
    section("Best sellers"); grid([p for p in catalog if p["is_best"]][:HOME_MAX])
    section("Exclusive offers", "Enter an active coupon code in your cart to apply the offer.")
    st.markdown(f"<div class='box'><b>SQUARE10</b> &nbsp;10% off orders above ₹499 (max ₹300). Free shipping above {money(FREE_SHIP_AT)}.</div>", unsafe_allow_html=True)
    section("Brand story")
    st.markdown("<div class='box'>A SQUARE is affordable everyday fashion with a streetwear edge. We make clothes that fit your day and your identity.</div>", unsafe_allow_html=True)
    section("Stay in the loop", "Get new drops and offers. Unsubscribe any time.")
    with st.form("news"):
        em = st.text_input("Email address"); ok = st.checkbox("I agree to receive A SQUARE marketing emails.")
        if st.form_submit_button("SUBSCRIBE"):
            if ok and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", em.strip()):
                con = db(); con.execute("INSERT INTO subscribers(email,created_at,consent) VALUES(?,?,1) ON CONFLICT(email) DO UPDATE SET created_at=EXCLUDED.created_at, consent=EXCLUDED.consent", (em.strip().lower(), datetime.now().isoformat())); con.commit(); con.close()
                st.success("You're subscribed.")
            else: st.error("Enter a valid email and tick the consent box.")

elif page == "shop":
    st.markdown("<h1 style='margin-top:18px'>Shop</h1>", unsafe_allow_html=True)
    cats = sorted({p["category"] for p in catalog} | {"Accessories", "Jeans", "Activewear"})
    sizes = sorted({s for p in catalog for s in p["sizes_l"]}); colors = sorted({c for p in catalog for c in p["colors_l"]})
    with st.expander("Filters & sorting", expanded=False):
        a, b, c = st.columns(3)
        q = a.text_input("Search", qp.get("q", ""))
        cat = b.multiselect("Category", cats, default=[qp["cat"]] if qp.get("cat") in cats else [])
        g = c.multiselect("Collection", ["Men", "Women", "Unisex"], default=[qp["g"]] if qp.get("g") in ("Men", "Women", "Unisex") else [])
        d, e, f, h = st.columns(4)
        sz = d.multiselect("Size", sizes); col = e.multiselect("Colour", colors)
        pmin = f.number_input("Min price", 0, 100000, 0, 100); pmax = h.number_input("Max price", 0, 100000, 100000, 100)
        i, j, k, l = st.columns(4)
        mind = i.selectbox("Discount", ["Any", "20%+", "30%+", "40%+"]); instock = j.checkbox("In stock only")
        only_new = k.checkbox("New arrivals", value=qp.get("new") == "1"); only_best = l.checkbox("Best sellers", value=qp.get("best") == "1")
        sort = st.selectbox("Sort by", ["Popularity", "Newest first", "Price: low to high", "Price: high to low", "Highest discount"])
    data = catalog[:]
    if q: data = [p for p in data if all(w in f"{p['name']} {p['category']} {p['description']} {p['colors']}".lower() for w in q.lower().split())]
    if cat: data = [p for p in data if p["category"] in cat]
    if g: data = [p for p in data if p["gender"] in g]
    if sz: data = [p for p in data if set(sz) & set(p["sizes_l"])]
    if col: data = [p for p in data if set(col) & set(p["colors_l"])]
    data = [p for p in data if pmin <= p["price"] <= pmax]
    if mind != "Any": data = [p for p in data if p["disc"] >= int(mind[:2])]
    if qp.get("sale") == "1": data = [p for p in data if p["disc"] > 0]
    if instock: data = [p for p in data if p["stock"] > 0]
    if only_new: data = [p for p in data if p["is_new"]]
    if only_best: data = [p for p in data if p["is_best"]]
    keyf = {"Popularity": (lambda p: -p["is_best"]), "Newest first": (lambda p: -p["id"]), "Price: low to high": (lambda p: p["price"]),
            "Price: high to low": (lambda p: -p["price"]), "Highest discount": (lambda p: -p["disc"])}[sort]
    data.sort(key=keyf)
    pages = max(1, -(-len(data) // PAGE_SIZE))
    pg = st.number_input("Page", 1, pages, 1) if pages > 1 else 1
    st.caption(f"{len(data)} styles")
    grid(data[(pg - 1) * PAGE_SIZE: pg * PAGE_SIZE])
    if not data and q:
        st.caption("Popular searches: t-shirt, hoodie, oversized, cargo")

elif page == "product":
    try: p = by_id.get(int(qp.get("id", 0)))
    except ValueError: p = None
    if not p: st.warning("This product is no longer available."); st.stop()
    l, r = st.columns([1.05, 1])
    with l:
        components.html(gallery(p["images_l"]), height=700)
    with r:
        st.markdown(f"<h1 style='margin:0'>{esc(p['name'])}</h1><div class='pp' style='font-size:24px'>{money(p['price'])}<s>{money(p['mrp'])}</s><em>{p['disc']}% OFF</em></div>", unsafe_allow_html=True)
        st.write(p["description"])
        st.caption(f"Fabric: {p['fabric'] or 'Cotton blend'}  ·  Fit: {p['fit'] or 'Regular'}")
        size = st.radio("Size", p["sizes_l"], index=None, horizontal=True)
        color = st.radio("Colour", p["colors_l"], index=None, horizontal=True)
        with st.expander("Size guide & recommendation"):
            h = st.number_input("Height (cm)", 120, 220, 170); w = st.number_input("Weight (kg)", 30, 160, 65)
            fit = st.selectbox("Preferred fit", ["Slim", "Regular", "Oversized"])
            if st.button("Suggest my size"):
                bmi_i = (w / ((h / 100) ** 2))
                order = ["XS", "S", "M", "L", "XL", "XXL"]
                idx = 0 if w < 50 else 1 if w < 60 else 2 if w < 72 else 3 if w < 85 else 4 if w < 100 else 5
                idx = max(0, min(5, idx + {"Slim": -1 if bmi_i < 21 else 0, "Regular": 0, "Oversized": 1}[fit]))
                st.info(f"Suggested size: **{order[idx]}**. This is general guidance, not a guaranteed fit. Check the product's size chart.")
        qty = st.number_input("Quantity", 1, max(1, min(10, p["stock"])), 1)
        st.caption(f"{'In stock' if p['stock'] > 0 else 'Out of stock'}  ·  Delivery in 4–7 days  ·  Easy returns and exchanges")
        if st.button("ADD TO CART", use_container_width=True, disabled=p["stock"] <= 0):
            if not size or not color: st.error("Select a size and a colour first.")
            elif not once(f"add_{p['id']}_{size}_{color}", 5): pass   # repeated click: ignore
            else:
                con = db()
                have = con.execute("SELECT COALESCE(SUM(qty),0) FROM carts WHERE sid=? AND product_id=? AND size=? AND color=?", (OWNER, p["id"], size, color)).fetchone()[0]
                if have + qty > p["stock"]: st.error(f"Only {p['stock']} available.")
                else:
                    con.execute("""INSERT INTO carts VALUES(?,?,?,?,?) ON CONFLICT(sid,product_id,size,color) DO UPDATE SET qty=carts.qty+EXCLUDED.qty""", (OWNER, p["id"], size, color, int(qty)))
                    con.commit(); con.close()
                    _im = img_src(p["images_l"][0])
                    st.session_state["_added"] = {"name": p["name"], "img": _im if _im.startswith("http") else ""}
                    st.rerun()
                con.close()
        st.markdown(f'<a target="_self" class="cta ghost" href="{url(p="shop", wish=p["id"])}">♡ Wishlist</a>', unsafe_allow_html=True)
        _added = st.session_state.pop("_added", None)
        if _added:
            _d = json.dumps({"name": _added["name"], "img": _added["img"], "cart": url(p="cart")}).replace("</", "<\\/")
            components.html("<script>(function(n){var P=window.parent;function go(){if(P.__sqFly){P.__sqFly(" + _d + ")}else if(n<40){n++;setTimeout(go,100)}}go()})(0)</script><!--" + str(time.time()) + "-->", height=0)

elif page == "wishlist":
    st.markdown("<h1 style='margin-top:18px'>Wishlist</h1>", unsafe_allow_html=True)
    items = [by_id[i] for i in wish_ids() if i in by_id]
    grid(items) if items else st.info("Nothing saved yet. Tap the heart on any product.")

elif page == "cart":
    st.markdown("<h1 style='margin-top:18px'>Your cart</h1>", unsafe_allow_html=True)
    rows = cart_rows()
    if not rows:
        st.info("Your cart is empty."); st.markdown(f'<a target="_self" class="cta" href="{url(p="shop")}">START SHOPPING</a>', unsafe_allow_html=True)
    else:
        con = db()
        for r in rows:
            c1, c2, c3, c4 = st.columns([1, 3, 1.3, 1.5])
            c1.markdown(f'<div class="cth" style="{bg(r["image"])}"></div>', unsafe_allow_html=True)
            c2.markdown(f"**{esc(r['name'])}**  \nSize {esc(r['size'])} · {esc(r['color'])}  \n{money(r['price'])}" + ("  \n:red[Only %d left]" % r["stock"] if r["qty"] > r["stock"] else ""))
            k = f"{r['pid']}{r['size']}{r['color']}"
            nq = c3.number_input("Qty", 1, 10, min(r["qty"], 10), key="q" + k)
            if nq != r["qty"]:
                con.execute("UPDATE carts SET qty=? WHERE sid=? AND product_id=? AND size=? AND color=?", (nq, OWNER, r["pid"], r["size"], r["color"])); con.commit(); st.rerun()
            if c4.button("Remove", key="r" + k):
                con.execute("DELETE FROM carts WHERE sid=? AND product_id=? AND size=? AND color=?", (OWNER, r["pid"], r["size"], r["color"])); con.commit(); st.rerun()
            if c4.button("Move to wishlist", key="m" + k):
                con.execute("INSERT INTO wishlist(sid,product_id) VALUES(?,?) ON CONFLICT(sid,product_id) DO NOTHING", (OWNER, r["pid"]))
                con.execute("DELETE FROM carts WHERE sid=? AND product_id=? AND size=? AND color=?", (OWNER, r["pid"], r["size"], r["color"])); con.commit(); st.rerun()
        con.close()
        code = st.text_input("Coupon code", st.session_state.get("coupon", "")).strip().upper(); st.session_state["coupon"] = code
        sub, disc, ship, total, msg = totals(rows, code)
        if msg: (st.success if disc or "Free" in msg else st.warning)(msg)
        left = max(0, FREE_SHIP_AT - (sub - disc))
        st.markdown(f"<div class='ship'><i style='width:{min(100, (sub-disc)/FREE_SHIP_AT*100):.0f}%'></i></div><div class='sub'>{'You have free shipping.' if left == 0 else f'Add {money(left)} more for free shipping.'}</div>", unsafe_allow_html=True)
        st.markdown(f"<div class='box'>Subtotal: {money(sub)}<br>Discount: −{money(disc)}<br>Shipping: {'FREE' if ship == 0 else money(ship)}<h2 style='margin:8px 0 0'>Total {money(total)}</h2></div>", unsafe_allow_html=True)
        if st.button("PROCEED TO CHECKOUT", use_container_width=True): go("checkout")

elif page == "checkout":
    st.markdown("<h1 style='margin-top:18px'>Checkout</h1>", unsafe_allow_html=True)
    rows = cart_rows()
    if not rows: st.warning("Your cart is empty."); st.stop()
    code = st.session_state.get("coupon", "")
    sub, disc, ship, total, _ = totals(rows, code)
    if not USER:
        st.info("Have an account? Log in to see this order later in My orders. You can also continue as a guest.")
        st.markdown(f'<a target="_self" class="cta ghost sm" href="{url(p="account")}">LOG IN / SIGN UP</a>', unsafe_allow_html=True)
    with st.form("co"):
        name = st.text_input("Full name *", USER["name"] if USER else ""); phone = st.text_input("Mobile number *", USER["phone"] if USER else "", max_chars=10); email = st.text_input("Email", USER["email"] if USER else "")
        a1 = st.text_input("House number and street *"); a2 = st.text_input("Locality *")
        c1, c2, c3 = st.columns(3); city = c1.text_input("City *"); state = c2.text_input("State *"); pin = c3.text_input("PIN code *", max_chars=6)
        note = st.text_area("Delivery instructions")
        pay = st.radio("Payment", ["Cash on Delivery", "UPI (needs payment gateway: coming in Phase 2)"])
        st.markdown(f"**Payable: {money(total)}**")
        go_btn = st.form_submit_button("PLACE ORDER", use_container_width=True)
    if go_btn:
        if not (name.strip() and a1.strip() and a2.strip() and city.strip() and state.strip()) or not re.fullmatch(r"[6-9]\d{9}", phone) or not re.fullmatch(r"\d{6}", pin) or (email.strip() and not re.fullmatch(EMAIL_RE, email.strip())):
            st.error("Enter your name, a valid 10-digit mobile number, a valid optional email, a 6-digit PIN code and the full address.")
        elif pay.startswith("UPI"):
            st.warning("Online payment is not connected yet. Choose Cash on Delivery for now.")
        elif not once("place_order", 10):
            st.info("Your order is being placed. Please wait a moment.")
        else:
            con = db(); oid = "ASQ" + datetime.now().strftime("%y%m%d") + uuid.uuid4().hex[:5].upper()
            try:
                con.execute("BEGIN")
                for r in rows:
                    if con.execute("UPDATE products SET stock=stock-? WHERE id=? AND stock>=?", (r["qty"], r["pid"], r["qty"])).rowcount == 0:
                        raise ValueError(f"{r['name']} no longer has enough stock.")
                sub, disc, ship, total, coupon_msg = totals(rows, code)
                coupon_applied = bool(code and (disc > 0 or coupon_msg == "Free shipping applied."))
                applied_code = code if coupon_applied else None
                if coupon_applied:
                    today = date.today().isoformat()
                    used = con.execute("""UPDATE coupons SET used=used+1 WHERE code=? AND active=1
                        AND (starts IS NULL OR starts<=?) AND (expires IS NULL OR expires>=?)
                        AND (usage_limit IS NULL OR used<usage_limit)""", (code, today, today)).rowcount
                    if not used:
                        raise ValueError("This coupon is no longer available. Please review your cart and try again.")
                con.execute("""INSERT INTO orders(id,created_at,customer,phone,email,address,items,subtotal,discount,shipping,total,payment,status,payment_status,coupon,customer_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (oid, datetime.now().strftime("%d %b %Y, %I:%M %p"), name.strip(), phone, email.strip(),
                    f"{a1}, {a2}, {city}, {state} - {pin}. {note}", json.dumps(rows), sub, disc, ship, total, "Cash on Delivery", "Order Placed", "COD Pending", applied_code, USER["id"] if USER else None))
                con.execute("DELETE FROM carts WHERE sid=?", (OWNER,)); con.commit()
                st.session_state["coupon"] = ""; load_catalog.clear(); con.close(); go("success", o=oid)
            except ValueError as e:
                con.rollback(); con.close(); st.session_state.pop("place_order", None); st.error(str(e))

elif page == "success":
    st.success("Order placed.")
    st.markdown(f"<h1>Thank you for choosing A SQUARE.</h1><p>Order number: <b>{esc(qp.get('o',''))}</b>. Pay cash when it arrives. Track it any time with this number and your mobile number.</p>", unsafe_allow_html=True)
    if USER: st.markdown(f'<a target="_self" class="cta" href="{url(p="account")}">VIEW MY ORDERS</a>', unsafe_allow_html=True)

elif page == "track":
    st.markdown("<h1 style='margin-top:18px'>Track your order</h1>", unsafe_allow_html=True)
    if st.session_state.get("flash"): st.success(st.session_state.pop("flash"))
    o = st.text_input("Order number").strip().upper(); ph = st.text_input("Registered mobile number").strip()
    if st.button("TRACK"):
        if not re.fullmatch(r"[A-Z0-9-]{6,32}", o) or not re.fullmatch(r"[6-9]\d{9}", ph):
            st.session_state["trk_error"] = "Enter a valid order number and registered 10-digit mobile number."
            st.session_state.pop("trk", None)
        else:
            track_key = "track:" + hashlib.sha256(ph.encode()).hexdigest()
            if is_locked(track_key):
                st.session_state["trk_error"] = "Too many attempts for this mobile number. Please try again in 10 minutes."
                st.session_state.pop("trk", None)
            else:
                con = db(); match = con.execute("SELECT 1 FROM orders WHERE id=? AND phone=?", (o, ph)).fetchone(); con.close()
                if match:
                    clear_fails(track_key); st.session_state["trk"] = (o, ph); st.session_state.pop("trk_error", None)
                else:
                    note_fail(track_key); st.session_state["trk_error"] = "No order matches those details."; st.session_state.pop("trk", None)
    if st.session_state.get("trk_error"): st.error(st.session_state.pop("trk_error"))
    trk = st.session_state.get("trk")
    if trk:
        con = db(); r = con.execute("SELECT * FROM orders WHERE id=? AND phone=?", trk).fetchone(); con.close()
        if r:
            st.markdown(order_html(r), unsafe_allow_html=True)
            cancel_ui(r, phone=trk[1])
        else: st.error("No order matches those details.")

elif page == "about":
    story = "".join(f"<p>{esc(x.strip())}</p>" for x in content("about_story").split("\n\n") if x.strip())
    st.markdown(f"""<div class="abhero"><h1>Wear your <span>identity.</span></h1>{story}
<div style="margin-top:18px"><a target="_self" class="cta" href="{url(p='shop')}">SHOP THE COLLECTION</a></div></div>""", unsafe_allow_html=True)
    section("What we stand for", "Four simple promises behind every piece.")
    st.markdown(f"""<div class="vals">
<div class="val"><div class="vi">🧵</div><b>Everyday comfort</b><span>Soft, breathable fabrics and honest fits made to be worn on repeat.</span></div>
<div class="val"><div class="vi">💸</div><b>Fair pricing</b><span>Streetwear style without the streetwear markup. Free shipping above {money(FREE_SHIP_AT)}.</span></div>
<div class="val"><div class="vi">🟩</div><b>Clean streetwear edge</b><span>Minimal silhouettes and a bold green-and-red signature you will recognise.</span></div>
<div class="val"><div class="vi">↩</div><b>Easy returns</b><span>Not the right fit? Returns and exchanges within 7 days.</span></div></div>""", unsafe_allow_html=True)
    section("Shop with confidence")
    st.markdown(f"""<div class="trust"><div><span class="ti">🚚</span><p style="margin:0"><b>Delivery in 4–7 days</b><span>Across India</span></p></div>
<div><span class="ti">🛡</span><p style="margin:0"><b>Cash on Delivery</b><span>Online payments coming soon</span></p></div>
<div><span class="ti">↩</span><p style="margin:0"><b>7-day returns</b><span>Easy exchanges</span></p></div>
<div><span class="ti">💬</span><p style="margin:0"><b>Real support</b><span>Chat with us on WhatsApp</span></p></div></div>""", unsafe_allow_html=True)
    sl = socials_html()
    if sl: section("Follow A SQUARE", "New drops, styling ideas and offers."); st.markdown(f'<div class="socs">{sl}</div>', unsafe_allow_html=True)

elif page == "contact":
    ph, em, addr, hrs = content("contact_phone"), content("contact_email"), content("address"), content("hours")
    ig, fb, wa_url, wa = social_links()
    st.markdown("""<div class="pagehead"><div><h2>Get in <span>touch</span></h2><div class="rule"><i></i>Questions about an order, sizing or returns? We are happy to help.</div></div></div>""", unsafe_allow_html=True)
    def ccard(cls, icon, title, sub, href="", label="", btn=""):
        b = f'<a target="_blank" rel="noopener noreferrer" class="cta sm {btn}" href="{esc(href)}">{label}</a>' if href else ""
        return f'<div class="ccard"><span class="soc {cls}">{icon}</span><div><h4>{title}</h4><p>{sub}</p>{b}</div></div>'
    cards = ""
    if wa: cards += ccard("wa", SOC["whatsapp"], "WhatsApp", esc(content("whatsapp")), wa_url, "Chat on WhatsApp", "wa")
    if ph: cards += ccard("ph", PHONE_ICO, "Call us", esc(ph), "tel:+" + intl(ph), "Call now")
    if em: cards += ccard("ml", MAIL_ICO, "Email", esc(em), "mailto:" + em, "Send an email")
    if addr or hrs: cards += ccard("pn2", PIN_ICO, "Visit / hours", (esc(addr) + "<br>" if addr else "") + esc(hrs))
    if ig: cards += ccard("ig", SOC["instagram"], "Instagram", "Follow us for new drops", ig, "Open Instagram")
    if fb: cards += ccard("fb", SOC["facebook"], "Facebook", "Like and follow our page", fb, "Open Facebook")
    if cards: st.markdown(f'<div class="ccards">{cards}</div>', unsafe_allow_html=True)
    else: st.markdown("<div class='box'>Contact details will appear here once they are added in <b>Admin → Contact &amp; About</b>. Meanwhile, send us a message below.</div>", unsafe_allow_html=True)
    section("Send us a message", "Leave your details and we will get back to you.")
    with st.form("msg", clear_on_submit=True):
        n1 = st.text_input("Your name *"); p1 = st.text_input("Mobile number *", max_chars=10); m1 = st.text_area("How can we help? *", max_chars=1000)
        if st.form_submit_button("SEND MESSAGE"):
            if n1.strip() and re.fullmatch(r"[6-9]\d{9}", p1) and m1.strip():
                con = db(); con.execute("INSERT INTO messages(created_at,name,phone,message) VALUES(?,?,?,?)", (datetime.now().strftime("%d %b %Y, %I:%M %p"), n1.strip(), p1, m1.strip())); con.commit(); con.close()
                st.success("Thanks! Your message has been received.")
            else: st.error("Enter your name, a valid 10-digit mobile number and your message.")
    section("Quick answers")
    for q_, a_ in [("How long does delivery take?", "Orders usually arrive in 4–7 days."),
                   ("What is the shipping charge?", f"Shipping is {money(SHIP_FEE)}, and free on orders above {money(FREE_SHIP_AT)}."),
                   ("Can I return or exchange an item?", "Yes. Returns and exchanges are accepted within 7 days of delivery."),
                   ("How can I pay?", "Cash on Delivery is currently available. Online payments are coming soon."),
                   ("Where is my order?", "Use Track Order in the top bar with your order number and mobile number.")]:
        with st.expander(q_): st.write(a_)

elif page == "account":
    if st.session_state.get("_to"): go(st.session_state.pop("_to"))
    if IS_ADMIN and not USER: go("admin")
    st.markdown("<h1 style='margin-top:18px'>My account</h1>", unsafe_allow_html=True)
    if not USER:
        st.caption("Log in to keep your cart, wishlist and orders safe across devices. You can still check out as a guest.")
        tl, ts = st.tabs(["Log in", "Create account"])
        with tl:
            with st.form("login"):
                li = st.text_input("Email"); lp = st.text_input("Password", type="password")
                if st.form_submit_button("LOG IN", use_container_width=True):
                    err = do_login(li, lp)
                    if err: st.error(err)
                    else: st.rerun()
            with st.expander("Forgot password?"):
                if not smtp_ready():
                    _ph = content("contact_phone")
                    st.info("Automatic reset by email is not switched on yet. Please contact us" + (f" on {_ph}" if _ph else "") + " and we will reset your password for you.")
                elif not st.session_state.get("rs_email"):
                    with st.form("rs1"):
                        r_e = st.text_input("Your account email")
                        if st.form_submit_button("SEND RESET CODE", use_container_width=True):
                            ok, msg = request_reset(r_e)
                            if ok: st.session_state["rs_email"] = r_e.strip().lower(); st.session_state["rs_msg"] = msg; st.rerun()
                            else: st.error(msg)
                else:
                    st.success(st.session_state.get("rs_msg", "Code sent."))
                    with st.form("rs2"):
                        r_c = st.text_input("6-digit code", max_chars=6); r_1 = st.text_input("New password (min 8 characters)", type="password"); r_2 = st.text_input("Confirm new password", type="password")
                        if st.form_submit_button("RESET PASSWORD", use_container_width=True):
                            err = confirm_reset(st.session_state["rs_email"], r_c, r_1, r_2)
                            if err: st.error(err)
                            else:
                                st.session_state.pop("rs_email", None); st.session_state.pop("rs_msg", None)
                                st.success("Password updated. You can now log in with your new password.")
                    if st.button("Use a different email", key="rs_back"): st.session_state.pop("rs_email", None); st.rerun()
        with ts:
            with st.form("signup"):
                s_n = st.text_input("Full name *"); s_e = st.text_input("Email *"); s_p = st.text_input("Mobile number", max_chars=10)
                s1 = st.text_input("Password * (min 8 characters)", type="password"); s2 = st.text_input("Confirm password *", type="password")
                if st.form_submit_button("CREATE ACCOUNT", use_container_width=True):
                    err = do_signup(s_n, s_e, s_p, s1, s2)
                    if err: st.error(err)
                    else: st.rerun()
        st.markdown(f"<div class='sub'>Just want to follow a parcel? <a target='_self' href='{url(p='track')}'><b>Track an order</b></a>.</div>", unsafe_allow_html=True)
    else:
        if st.session_state.get("flash"): st.success(st.session_state.pop("flash"))
        h1, h2 = st.columns([4, 1])
        h1.markdown(f"<div class='box' style='display:flex;gap:16px;align-items:center'>{avatar_html(USER, 72, 30)}<div><b style='font-size:20px'>{esc(USER['name'])}</b><br>{esc(USER['email'])}{(' · ' + esc(USER['phone'])) if USER['phone'] else ''}</div></div>", unsafe_allow_html=True)
        if h2.button("LOG OUT", use_container_width=True, key="cust_logout"):
            end_session("customer"); go("home")
        with st.expander("Profile photo"):
            pic = st.file_uploader("Choose a photo (JPG, PNG or WebP, max 2 MB)", type=["jpg", "jpeg", "png", "webp"], key="av_up")
            if pic is not None: st.image(pic.getvalue(), width=120)
            b1, b2 = st.columns(2)
            if b1.button("SAVE PHOTO", use_container_width=True, key="av_save", disabled=pic is None):
                err = save_avatar(USER["id"], pic, USER["avatar"])
                if err: st.error(err)
                else: st.session_state["flash"] = "Profile photo updated."; st.rerun()
            if USER["avatar"] and b2.button("REMOVE PHOTO", use_container_width=True, key="av_rm"):
                remove_avatar(USER["id"], USER["avatar"]); st.session_state["flash"] = "Profile photo removed."; st.rerun()
        with st.expander("Edit my details"):
            with st.form("prof"):
                e_n = st.text_input("Full name", USER["name"]); e_p = st.text_input("Mobile number", USER["phone"], max_chars=10)
                if st.form_submit_button("SAVE"):
                    if not e_n.strip(): st.error("Name cannot be empty.")
                    elif e_p.strip() and not re.fullmatch(r"[6-9]\d{9}", e_p.strip()): st.error("Enter a valid 10-digit mobile number.")
                    else:
                        con = db(); con.execute("UPDATE customers SET name=?,phone=? WHERE id=?", (e_n.strip(), e_p.strip(), USER["id"])); con.commit(); con.close()
                        st.session_state["flash"] = "Details updated."; st.rerun()
        with st.expander("Change password"):
            with st.form("chpw"):
                o_pw = st.text_input("Current password", type="password"); n1 = st.text_input("New password (min 8 characters)", type="password"); n2 = st.text_input("Confirm new password", type="password")
                if st.form_submit_button("UPDATE PASSWORD"):
                    con = db(); cur = con.execute("SELECT password_hash FROM customers WHERE id=?", (USER["id"],)).fetchone()
                    if not cur or not check_pw(o_pw, cur["password_hash"]): st.error("Current password is incorrect.")
                    elif len(n1) < 8: st.error("New password must be at least 8 characters.")
                    elif n1 != n2: st.error("The two new passwords do not match.")
                    else:
                        con.execute("UPDATE customers SET password_hash=? WHERE id=?", (hash_pw(n1), USER["id"]))
                        con.execute("DELETE FROM auth_sessions WHERE customer_id=? AND sid<>?", (USER["id"], SID))
                        con.commit(); st.success("Password updated. Other signed-in devices have been logged out.")
                    con.close()
        section("My orders")
        con = db()
        orders = con.execute("SELECT * FROM orders WHERE customer_id=? ORDER BY to_timestamp(created_at, 'DD Mon YYYY, HH12:MI AM') DESC NULLS LAST, id DESC", (USER["id"],)).fetchall()
        con.close()
        if not orders: st.info("No orders yet. Your next order will show up here.")
        for i, o in enumerate(orders):
            with st.expander(f"{o['id']}  ·  {o['created_at']}  ·  {money(o['total'])}  ·  {o['status']}", expanded=(i == 0)):
                st.markdown(order_html(o), unsafe_allow_html=True)
                cancel_ui(o, customer_id=USER["id"])

elif page == "admin":
    st.markdown("<h1 style='margin-top:18px'>Admin</h1>", unsafe_allow_html=True)
    if not ADMIN_PW: st.error("Admin is disabled. Set ASQUARE_ADMIN_PASSWORD (and optionally ASQUARE_ADMIN_ID) in Streamlit secrets or the environment."); st.stop()
    if st.session_state.get("_to"): go(st.session_state.pop("_to"))
    if not IS_ADMIN: go("account")   # single login: the admin signs in on the normal login page
    lo1, lo2 = st.columns([5, 1])
    lo1.caption(f"Signed in as admin ({esc(ADMIN_ID)}).")
    if lo2.button("LOG OUT", key="adm_logout", use_container_width=True):
        end_session("admin"); go("home")
    t1, t2, t3, t4, t5, t6, t7 = st.tabs(["Overview", "Products", "Orders", "Coupons", "Homepage", "Contact & About", "Customers"])
    con = db()
    with t1:
        o = con.execute("SELECT COUNT(*) n, COALESCE(SUM(total),0) s FROM orders WHERE status!='Cancelled'").fetchone()
        a, b, c = st.columns(3); a.metric("Orders", o["n"]); b.metric("Revenue", money(o["s"])); c.metric("Low stock (<8)", con.execute("SELECT COUNT(*) FROM products WHERE stock<8 AND active=1").fetchone()[0])
    with t2:
        CATS = ["T-Shirts", "Hoodies", "Shirts", "Sweatshirts", "Bottomwear", "Jeans", "Accessories", "Activewear"]
        if st.session_state.get("flash"): st.success(st.session_state.pop("flash"))

        def _supabase_storage():
            try:
                supabase_url = st.secrets["SUPABASE_URL"]
                service_key = st.secrets["SUPABASE_SERVICE_ROLE_KEY"]
            except Exception:
                supabase_url = os.getenv("SUPABASE_URL", "")
                service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
            if not supabase_url or not service_key:
                raise RuntimeError(
                    "Product image storage is not configured. Add SUPABASE_URL and "
                    "SUPABASE_SERVICE_ROLE_KEY to Streamlit secrets."
                )
            from supabase import create_client
            return create_client(supabase_url, service_key)

        def _rm_upload(path):
            # Product images are stored in Supabase Storage. We intentionally do not
            # delete remote files automatically because an image may be reused elsewhere.
            if str(path or "").startswith(("http://", "https://")):
                return
            try:
                f = Path(path)
                if f.is_file() and f.resolve().parent == UPLOADS.resolve(): f.unlink()
            except OSError:
                pass

        def _save_uploads(files):
            out = []
            client = _supabase_storage()
            bucket = client.storage.from_("product-images")
            for f in files or []:
                suffix = Path(f.name).suffix.lower()
                object_path = f"{uuid.uuid4().hex}{suffix}"
                mime = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                bucket.upload(
                    object_path,
                    f.getvalue(),
                    {"content-type": mime, "cache-control": "3600", "upsert": "false"},
                )
                out.append(bucket.get_public_url(object_path))
            return out

        st.dataframe(read_df(
            "SELECT id,name,category,gender,price,mrp,stock,featured,is_new,is_best,"
            "CASE active WHEN 1 THEN 'Visible' ELSE 'Hidden' END AS status FROM products ORDER BY id DESC", con),
            hide_index=True, use_container_width=True)

        # ---------- manage an existing product: edit / hide / delete ----------
        st.markdown("### Manage a product")
        prows = con.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
        if not prows:
            st.info("No products yet. Add your first product below.")
        else:
            labels = {r["id"]: f"#{r['id']}  {r['name']}" + ("   (hidden)" if not r["active"] else "") for r in prows}
            sel = st.selectbox("Choose a product", list(labels), format_func=lambda i: labels[i], key="mp_sel")
            p = con.execute("SELECT * FROM products WHERE id=?", (sel,)).fetchone()
            try: imgs = json.loads(p["images"] or "[]") or []
            except Exception: imgs = []
            if not imgs and p["image"]: imgs = [p["image"]]
            K = lambda s: f"{s}_{sel}"

            status = "Visible in store" if p["active"] else "Hidden from store"
            st.markdown(f"**Status:** {status}  ·  **Stock:** {p['stock']}  ·  **Price:** {money(p['price'])}")
            if imgs:
                st.markdown('<div class="gth">' + "".join(f'<i style="{bg(im)}"></i>' for im in imgs[:8]) + "</div>", unsafe_allow_html=True)

            a1, a2 = st.columns(2)
            if a1.button("Hide from store" if p["active"] else "Show in store", key=K("vis"), use_container_width=True):
                con.execute("UPDATE products SET active=? WHERE id=?", (0 if p["active"] else 1, sel)); con.commit(); load_catalog.clear()
                st.session_state["flash"] = "Product is now hidden from the store." if p["active"] else "Product is now visible in the store."
                st.rerun()
            a2.caption("Hidden products stay saved here but customers cannot see or buy them.")

            st.markdown("#### Edit details")
            with st.form(K("edit")):
                n = st.text_input("Name", p["name"] or "", key=K("en"))
                cats = CATS + ([p["category"]] if p["category"] and p["category"] not in CATS else [])
                cat = st.selectbox("Category", cats, index=cats.index(p["category"]) if p["category"] in cats else 0, key=K("ec"))
                cols = ["Men", "Women", "Unisex"]
                gen = st.selectbox("Collection", cols, index=cols.index(p["gender"]) if p["gender"] in cols else 2, key=K("eg"))
                c1, c2, c3 = st.columns(3)
                pr = c1.number_input("Selling price", min_value=1.0, value=float(p["price"] or 1), step=1.0, key=K("ep"))
                mr = c2.number_input("MRP", min_value=1.0, value=float(p["mrp"] or p["price"] or 1), step=1.0, key=K("em"))
                sk = c3.number_input("Stock", min_value=0, value=int(p["stock"] or 0), step=1, key=K("es"))
                ds = st.text_area("Description", p["description"] or "", key=K("ed"))
                sz = st.text_input("Sizes (comma separated)", p["sizes"] or "", key=K("ez"))
                cl = st.text_input("Colours (comma separated)", p["colors"] or p["color"] or "", key=K("el"))
                f1, f2 = st.columns(2)
                fab = f1.text_input("Fabric", p["fabric"] or "", key=K("efa"))
                fit = f2.text_input("Fit", p["fit"] or "", key=K("efi"))
                keep = st.multiselect("Images to keep (remove any you no longer want)", imgs, default=imgs,
                                      format_func=lambda x: f"Image {imgs.index(x) + 1}", key=K("ek")) if imgs else []
                new_imgs = st.file_uploader("Add more images (jpg/png/webp, max 5 MB each)", accept_multiple_files=True,
                                            type=["jpg", "jpeg", "png", "webp"], key=K("eu"))
                g1, g2, g3 = st.columns(3)
                ft = g1.checkbox("Featured", bool(p["featured"]), key=K("eft")); nw = g2.checkbox("New arrival", bool(p["is_new"]), key=K("enw"))
                bs = g3.checkbox("Best seller", bool(p["is_best"]), key=K("ebs"))
                if st.form_submit_button("SAVE CHANGES", use_container_width=True):
                    if not n.strip(): st.error("Product name cannot be empty.")
                    elif mr < pr: st.error("MRP cannot be lower than the selling price.")
                    elif any(f.size > 5_000_000 for f in new_imgs or []): st.error("Each image must be under 5 MB.")
                    elif not keep and not new_imgs: st.error("Keep or upload at least one image.")
                    else:
                        paths = list(keep) + _save_uploads(new_imgs)
                        for im in imgs:
                            if im not in keep: _rm_upload(im)
                        con.execute("""UPDATE products SET name=?,category=?,gender=?,price=?,mrp=?,description=?,image=?,images=?,sizes=?,stock=?,
                            color=?,colors=?,fabric=?,fit=?,featured=?,is_new=?,is_best=? WHERE id=?""",
                            (n.strip(), cat, gen, pr, mr, ds, paths[0], json.dumps(paths), sz.strip(), int(sk),
                             cl.split(",")[0].strip(), cl.strip(), fab.strip(), fit.strip(), int(ft), int(nw), int(bs), sel))
                        con.commit(); load_catalog.clear()
                        st.session_state["flash"] = "Changes saved."; st.rerun()

            with st.expander("Delete this product"):
                st.warning("This permanently removes the product and its uploaded images. Past orders keep their own copy of the item details. "
                           "If you only want to take it off the store for now, use Hide instead.")
                sure = st.checkbox("Yes, delete this product permanently", key=K("sure"))
                if st.button("DELETE PRODUCT", disabled=not sure, key=K("del")):
                    for im in imgs: _rm_upload(im)
                    con.execute("DELETE FROM carts WHERE product_id=?", (sel,))
                    con.execute("DELETE FROM wishlist WHERE product_id=?", (sel,))
                    con.execute("DELETE FROM products WHERE id=?", (sel,))
                    con.commit(); load_catalog.clear()
                    try: del st.session_state["mp_sel"]
                    except KeyError: pass
                    st.session_state["flash"] = "Product deleted."; st.rerun()

        # ---------- add a new product ----------
        with st.expander("Add a new product"):
            with st.form("np"):
                n = st.text_input("Name"); cat = st.selectbox("Category", CATS); gen = st.selectbox("Collection", ["Men", "Women", "Unisex"])
                pr = st.number_input("Selling price", min_value=1.0, value=1.0, step=1.0); mr = st.number_input("MRP", min_value=1.0, value=1.0, step=1.0)
                ds = st.text_area("Description")
                sz = st.text_input("Sizes (comma separated)", "S,M,L,XL"); cl = st.text_input("Colours (comma separated)", "Black")
                sk = st.number_input("Stock", min_value=0, value=0, step=1)
                ims = st.file_uploader("Images (jpg/png/webp, max 5 MB each)", accept_multiple_files=True, type=["jpg", "jpeg", "png", "webp"])
                fl, nw, bs = st.columns(3); ft = fl.checkbox("Featured"); nw2 = nw.checkbox("New arrival"); bs2 = bs.checkbox("Best seller")
                if st.form_submit_button("PUBLISH PRODUCT"):
                    if not n.strip(): st.error("Enter a product name.")
                    elif mr < pr: st.error("MRP cannot be lower than the selling price.")
                    elif not ims: st.error("Add at least one image.")
                    elif any(f.size > 5_000_000 for f in ims): st.error("Each image must be under 5 MB.")
                    elif not once("np_publish", 10): st.info("Already published. Please wait a moment.")
                    else:
                        paths = _save_uploads(ims)
                        con.execute("""INSERT INTO products(name,category,gender,price,mrp,description,image,images,sizes,stock,color,colors,featured,is_new,is_best)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (n.strip(), cat, gen, pr, mr, ds, paths[0], json.dumps(paths), sz, int(sk),
                                                                      cl.split(",")[0].strip(), cl, int(ft), int(nw2), int(bs2)))
                        con.commit(); load_catalog.clear()
                        st.session_state["flash"] = "Product published."; st.rerun()
    with t3:
        od = read_df("SELECT id,created_at,customer,phone,total,payment,payment_status,status,cancel_reason FROM orders ORDER BY to_timestamp(created_at, 'DD Mon YYYY, HH12:MI AM') DESC NULLS LAST, id DESC", con)
        st.dataframe(od, hide_index=True, use_container_width=True)
        if not od.empty:
            oid = st.selectbox("Order", od["id"].tolist())
            current_order = con.execute("SELECT status,payment_status FROM orders WHERE id=?", (oid,)).fetchone()
            status_options = ["Order Placed", "Confirmed", "Processing", "Packed", "Shipped", "Out for Delivery", "Delivered", "Cancelled", "Return Requested", "Returned / Refunded"]
            payment_options = ["Pending", "Paid", "Failed", "Refunded", "Refund Pending", "COD Pending", "COD Collected", "Cancelled"]
            current_status = current_order["status"] if current_order and current_order["status"] in status_options else "Order Placed"
            current_payment = current_order["payment_status"] if current_order and current_order["payment_status"] in payment_options else "Pending"
            stt = st.selectbox("Order status", status_options, index=status_options.index(current_status))
            ps = st.selectbox("Payment status", payment_options, index=payment_options.index(current_payment))
            if st.button("UPDATE ORDER"):
                prev = con.execute("SELECT * FROM orders WHERE id=? FOR UPDATE", (oid,)).fetchone()
                if prev and prev["status"] == "Cancelled" and stt != "Cancelled":
                    st.error("A cancelled order cannot be reopened here. Create a new order if the customer still wants the items.")
                elif prev and stt == "Cancelled" and prev["status"] not in CANCELLABLE and prev["status"] != "Cancelled":
                    st.error("Only orders not yet packed can be cancelled here. For shipped or delivered orders, use the return workflow.")
                else:
                    con.execute("UPDATE orders SET status=?,payment_status=? WHERE id=?", (stt, ps, oid))
                    if prev and prev["status"] != "Cancelled" and stt == "Cancelled":
                        restock(con, prev); load_catalog.clear()
                    con.commit(); st.success("Updated.")
    with t4:
        st.dataframe(read_df("SELECT * FROM coupons", con), hide_index=True, use_container_width=True)
        with st.form("cp"):
            cc = st.text_input("Code").upper(); kd = st.selectbox("Type", ["percent", "fixed", "freeship"]); vl = st.number_input("Value", 0.0)
            mo = st.number_input("Minimum order", 0.0); mx = st.number_input("Max discount (0 = none)", 0.0); ex = st.text_input("Expiry (YYYY-MM-DD, optional)"); ul = st.number_input("Usage limit", 1, value=100)
            if st.form_submit_button("SAVE COUPON") and cc:
                con.execute("INSERT INTO coupons(code,kind,value,min_order,max_discount,expires,usage_limit,active) VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(code) DO UPDATE SET kind=EXCLUDED.kind,value=EXCLUDED.value,min_order=EXCLUDED.min_order,max_discount=EXCLUDED.max_discount,starts=NULL,expires=EXCLUDED.expires,usage_limit=EXCLUDED.usage_limit,used=0,active=EXCLUDED.active", (cc, kd, vl, mo, mx or None, ex or None, ul)); con.commit(); st.success("Saved.")
    with t5:
        for k, lbl in [("announce", "Announcement bar"), ("hero_title", "Hero title"), ("hero_text", "Hero text"), ("hero_image", "Hero image URL")]:
            v = st.text_input(lbl, content(k), key="c" + k)
            if v != content(k): con.execute("UPDATE site_content SET v=? WHERE k=?", (v, k)); con.commit(); _content_all.clear()
    with t6:
        st.caption("These details appear on the Contact page, the About page and the footer. Leave a field empty to hide it.")
        with st.form("contact_settings"):
            f_ph = st.text_input("Contact phone number", content("contact_phone"), placeholder="+91 98765 43210")
            f_wa = st.text_input("WhatsApp number (customers are sent straight to a WhatsApp chat)", content("whatsapp"), placeholder="+91 98765 43210")
            f_em = st.text_input("Email", content("contact_email"), placeholder="hello@yourbrand.com")
            f_ad = st.text_input("Address (optional)", content("address")); f_hr = st.text_input("Working hours", content("hours"))
            f_ig = st.text_input("Instagram link or @handle", content("instagram"), placeholder="https://instagram.com/yourhandle")
            f_fb = st.text_input("Facebook page link", content("facebook"), placeholder="https://facebook.com/yourpage")
            f_st = st.text_area("About story (leave a blank line between paragraphs)", content("about_story"), height=220)
            if st.form_submit_button("SAVE CONTACT & ABOUT"):
                errs = []
                for lbl, v in (("Contact phone", f_ph), ("WhatsApp number", f_wa)):
                    if v.strip() and not 10 <= len(digits(v)) <= 13: errs.append(f"{lbl} must have 10 to 13 digits.")
                if f_em.strip() and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", f_em.strip()): errs.append("Enter a valid email address.")
                for lbl, v, base in (("Instagram", f_ig, "https://instagram.com/"), ("Facebook", f_fb, "https://facebook.com/")):
                    if v.strip() and not re.fullmatch(r"https?://[^\s\"'<>]+", clean_url(v, base)): errs.append(f"{lbl} link is not valid.")
                if errs:
                    for e_ in errs: st.error(e_)
                else:
                    for k_, v_ in {"contact_phone": f_ph, "whatsapp": f_wa, "contact_email": f_em, "address": f_ad, "hours": f_hr,
                                   "instagram": f_ig, "facebook": f_fb, "about_story": f_st}.items():
                        con.execute("INSERT INTO site_content(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=EXCLUDED.v", (k_, v_.strip()))
                    con.commit(); _content_all.clear(); st.success("Saved. Your Contact page and footer are updated.")
        st.markdown("**Customer messages**")
        st.dataframe(read_df("SELECT created_at,name,phone,message FROM messages ORDER BY id DESC", con), hide_index=True, use_container_width=True)
    with t7:
        cdf = read_df("SELECT id,name,email,phone,created_at,last_login FROM customers ORDER BY id DESC", con)
        st.dataframe(cdf, hide_index=True, use_container_width=True)
        if cdf.empty: st.info("No customers have signed up yet.")
        else:
            st.markdown("**Reset a customer's password** (for customers who cannot receive the email code)")
            lab = {int(r.id): f"{r['name']}  ·  {r['email']}" for _, r in cdf.iterrows()}
            cid = st.selectbox("Customer", list(lab), format_func=lambda i: lab[i], key="rc_sel")
            tmp = st.text_input("New temporary password (min 8 characters)", type="password", key="rc_pw")
            if st.button("RESET PASSWORD", key="rc_go"):
                if len(tmp) < 8: st.error("Use at least 8 characters.")
                else:
                    con.execute("UPDATE customers SET password_hash=? WHERE id=?", (hash_pw(tmp), cid))
                    con.execute("DELETE FROM auth_sessions WHERE customer_id=?", (cid,)); con.commit()
                    st.success("Password reset. Share the temporary password with the customer and ask them to change it under My account → Change password.")
    con.close()

else:
    st.warning("Page not found.")

# ============================ FOOTER ============================
_fp = content("contact_phone")
st.markdown(f"""<div class="foot"><div><img src="{logo_uri}" alt="A SQUARE"><br>© 2026 A SQUARE</div>
<div class="fr"><div><a target="_self" href="{url(p='shop')}">Shop</a> · <a target="_self" href="{url(p='about')}">About</a> · <a target="_self" href="{url(p='contact')}">Contact</a> · <a target="_self" href="{url(p='track')}">Track order</a></div>
{f'<div><a href="tel:+{intl(_fp)}">📞 {esc(_fp)}</a></div>' if _fp else ''}<div class="socs">{socials_html()}</div></div></div>""", unsafe_allow_html=True)

# ---- animation helper: fly the product into the cart, then show a pop-up ----
FX_JS = r"""<script>
function sqFx(){
  var D=document,W=window;
  function q(s){return D.querySelector(s);}
  function seen(el){if(!el){return false;}var r=el.getBoundingClientRect();return r.width>0&&r.bottom>8&&r.top<W.innerHeight-8&&r.right>0&&r.left<W.innerWidth;}
  function mid(el){var r=el.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2};}
  function addBtn(){var b=D.querySelectorAll("button");for(var i=0;i<b.length;i++){if(/add to cart/i.test(b[i].textContent||"")){return b[i];}}return null;}
  W.__sqFly=function(d){
    try{
      var old=D.querySelector(".sqtoast");if(old){old.remove();}
      var t=D.createElement("div");t.className="sqtoast";
      var ic=D.createElement("span");ic.className="tic";ic.innerHTML='<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';
      var tx=D.createElement("span"),b=D.createElement("b"),sm=D.createElement("small");
      b.textContent="Added to cart";sm.textContent=d.name||"";tx.appendChild(b);tx.appendChild(sm);
      var a=D.createElement("a");a.textContent="VIEW CART";a.href=d.cart;a.target="_self";
      t.appendChild(ic);t.appendChild(tx);t.appendChild(a);D.body.appendChild(t);
      var hdr=q(".cartlink .ic"),useHdr=seen(hdr),tgt;
      if(useHdr){tgt=mid(hdr);}else{var r=ic.getBoundingClientRect();tgt={x:r.left+r.width/2,y:r.top+r.height/2-30};}
      var btn=addBtn(),s=btn?mid(btn):{x:W.innerWidth/2,y:W.innerHeight*0.6};
      var chip=D.createElement("div");chip.className="sqchip";
      if(d.img){chip.style.backgroundImage="url('"+String(d.img).replace(/'/g,"%27")+"')";}
      chip.style.left=(s.x-32)+"px";chip.style.top=(s.y-32)+"px";D.body.appendChild(chip);
      var dx=tgt.x-s.x,dy=tgt.y-s.y,done=false;
      function land(){
        if(done){return;}done=true;
        try{chip.remove();}catch(e){}
        t.classList.add("on");
        try{
          if(useHdr&&hdr.animate){hdr.animate([{transform:"scale(1)"},{transform:"scale(1.4) rotate(-10deg)"},{transform:"scale(1)"}],{duration:450});}
          var bd=q(".cartlink .badge");if(bd&&bd.animate){bd.animate([{transform:"scale(1)"},{transform:"scale(1.8)"},{transform:"scale(1)"}],{duration:500});}
        }catch(e){}
        setTimeout(function(){t.classList.remove("on");setTimeout(function(){try{t.remove();}catch(e){}},500);},4500);
      }
      if(chip.animate){
        var an=chip.animate([
          {transform:"translate(0,0) scale(1)",opacity:1,offset:0},
          {transform:"translate("+(dx*0.4)+"px,"+(dy*0.35-90)+"px) scale(.85)",opacity:1,offset:0.45},
          {transform:"translate("+dx+"px,"+dy+"px) scale(.28)",opacity:0.9,offset:1}
        ],{duration:850,easing:"cubic-bezier(.45,.05,.35,1)",fill:"forwards"});
        an.onfinish=land;setTimeout(land,1400);
      }else{land();}
    }catch(e){}
  };
}
(function(){
  try{
    var P=window.parent;
    if(P.__sqFxInit){return;}
    P.__sqFxInit=true;
    var s=P.document.createElement("script");
    s.textContent="("+sqFx.toString()+")();";
    P.document.head.appendChild(s);
  }catch(e){}
})();
</script>"""
components.html(FX_JS, height=0)
