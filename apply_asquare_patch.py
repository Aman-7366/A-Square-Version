"""
A SQUARE store upgrade patch.
Usage (run in the folder that contains app.py):
    python apply_asquare_patch.py            # patches app.py
    python apply_asquare_patch.py my_app.py  # patches another file name

It makes a backup (app.py.bak) first and stops without changing anything if any
expected piece of code is not found.

What it adds (your colours and theme are untouched):
 1. Product cards: second photo on hover + quick-add size chips
 2. Product page: size and colour chips, Fabric/Shipping/PIN-check accordions,
    working wishlist button, sticky "Add to cart" bar on mobile
 3. Add-to-cart pop-up now works from every page (used by quick add)
"""
import sys, shutil

path = sys.argv[1] if len(sys.argv) > 1 else "app.py"
src = open(path, encoding="utf-8", newline="").read().replace("\r\n", "\n")
out = src
log = []


def swap(old, new, label):
    global out
    n = out.count(old)
    if n != 1:
        sys.exit(f"STOPPED: '{label}' expected 1 match but found {n}. No changes were made.")
    out = out.replace(old, new)
    log.append(label)


# ---------------------------------------------------------------- imports
swap("from datetime import datetime, date\n",
     "from datetime import datetime, date, timedelta\n", "import timedelta")

# ---------------------------------------------------------------- CSS
NEW_CSS = r'''CSS += """
/* ===================== QUICK ADD, HOVER IMAGE, SIZE CHIPS, MOBILE BUY BAR ===================== */
.pcard .imw{position:relative;border-radius:10px;overflow:hidden}
.pcard .im{position:relative}
.pcard .ph2{position:absolute;inset:0;opacity:0;transition:opacity .35s,transform .3s}
.pcard:hover .ph2{opacity:1}
.pcard .qa{position:absolute;left:6px;right:6px;bottom:6px;z-index:3;background:rgba(8,11,9,.94);border:1px solid var(--line);border-radius:10px;padding:8px;
  transform:translateY(125%);opacity:0;transition:transform .3s cubic-bezier(.2,.7,.2,1),opacity .2s}
.pcard:hover .qa,.pcard:focus-within .qa{transform:translateY(0);opacity:1}
.pcard .qh{font-size:11px;color:var(--muted);margin-bottom:6px}
.pcard .qchips{display:flex;gap:6px;flex-wrap:wrap}
.pcard .qc{min-width:34px;height:32px;padding:0 8px;border:1px solid #3a4a40;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;font-size:13px;font-weight:600;transition:background .2s,border-color .2s,color .2s}
@M .pcard .qc{color:var(--text)!important}
@M .pcard .qc:hover{background:var(--green);border-color:var(--green);color:#05140b!important}
@media(hover:none){.pcard .qa,.pcard .ph2{display:none}}

/* size + colour radios on the product page become chips */
.st-key-chips_size [role="radiogroup"],.st-key-chips_color [role="radiogroup"]{gap:8px!important;flex-wrap:wrap}
.st-key-chips_size label,.st-key-chips_color label{min-width:44px;min-height:40px;padding:0 14px!important;margin:0!important;border:1px solid #3a4a40;border-radius:10px;background:transparent;
  display:flex!important;align-items:center;justify-content:center;cursor:pointer;transition:border-color .2s,background .2s}
.st-key-chips_size label>div:first-child,.st-key-chips_color label>div:first-child{display:none!important}
.st-key-chips_size label:hover,.st-key-chips_color label:hover{border-color:var(--green)}
.st-key-chips_size label:has(input:checked),.st-key-chips_color label:has(input:checked){background:var(--green)!important;border-color:var(--green)!important}
.stApp .st-key-chips_size label:has(input:checked) p,.stApp .st-key-chips_color label:has(input:checked) p{color:#05140b!important;font-weight:700}

/* keyboard focus */
a:focus-visible,button:focus-visible{outline:2px solid var(--green);outline-offset:2px}

/* add-to-cart button: becomes a sticky bar on phones */
.st-key-buybar div.stButton>button{width:100%}
@media(max-width:700px){
  .st-key-buybar{position:fixed;left:0;right:0;bottom:0;z-index:9999;background:#111713;border-top:1px solid var(--green);padding:10px 14px calc(10px + env(safe-area-inset-bottom))!important}
  .st-key-buybar div.stButton>button{min-height:48px}
  .sqtoast{bottom:92px}
}
"""
CSS = CSS.replace("@M ", '.stApp [data-testid="stMarkdownContainer"] ').replace("@SEARCH", SEARCH_ICON)'''
swap('''CSS = CSS.replace("@M ", '.stApp [data-testid="stMarkdownContainer"] ').replace("@SEARCH", SEARCH_ICON)''',
     NEW_CSS, "CSS")

# ---------------------------------------------------------------- quick-add handler
swap('''    del qp["wish"]

def go(p, **kw):''',
     r'''    del qp["wish"]

# quick add from a product card: ?qa=<product id>&qs=<size> adds 1 piece in the product's first colour
if "qa" in qp:
    try:
        _qpid, _qs = int(qp["qa"]), qp.get("qs", "")
        _p = by_id.get(_qpid)
        if _p and _qs in _p["sizes_l"] and _p["stock"] > 0 and once(f"qa_{_qpid}_{_qs}", 3):
            _col = _p["colors_l"][0] if _p["colors_l"] else (_p["color"] or "")
            con = db()
            have = con.execute("SELECT COALESCE(SUM(qty),0) FROM carts WHERE sid=? AND product_id=? AND size=? AND color=?", (OWNER, _qpid, _qs, _col)).fetchone()[0]
            if have + 1 <= _p["stock"]:
                con.execute("""INSERT INTO carts VALUES(?,?,?,?,?) ON CONFLICT(sid,product_id,size,color) DO UPDATE SET qty=carts.qty+EXCLUDED.qty""", (OWNER, _qpid, _qs, _col, 1))
                con.commit()
                _im = img_src(_p["images_l"][0])
                st.session_state["_added"] = {"name": _p["name"] + " · " + _qs, "img": _im if _im.startswith("http") else ""}
            else:
                st.toast("Only " + str(_p["stock"]) + " available.")
            con.close()
    except ValueError:
        pass
    for _k in ("qa", "qs"):
        qp.pop(_k, None)

def go(p, **kw):''', "quick-add handler")

# ---------------------------------------------------------------- product card
swap('''    keep = {k: v for k, v in qp.items() if k not in ("sid", "p", "wish")}''',
     r'''    keep = {k: v for k, v in qp.items() if k not in ("sid", "p", "wish", "qa", "qs")}
    ph2 = f'<span class="ph ph2" aria-hidden="true" style="{bg(p["images_l"][1])}"></span>' if len(p["images_l"]) > 1 and p["images_l"][1] else ""
    qa = ""
    if p["stock"] > 0 and p["sizes_l"]:
        chips = "".join(f'<a target="_self" class="qc" href="{url(p=page, qa=p["id"], qs=s, **keep)}">{esc(s)}</a>' for s in p["sizes_l"][:6])
        qa = f'<div class="qa"><div class="qh">Quick add · {esc(p["colors_l"][0]) if p["colors_l"] else ""}</div><div class="qchips">{chips}</div></div>\'''',
     "card: keep + hover image + quick add")
# (the line above ends with an escaped quote so the raw string stays valid; fix it)
out = out.replace("</div></div>\\'", "</div></div>'")

swap('''    return f"""<div class="pcard"><a target="_self" class="im" href="{url(p='product', id=p['id'])}"><span class="ph" role="img" aria-label="{esc(p['name'])}" style="{bg(p['images_l'][0])}"></span></a>''',
     '''    return f"""<div class="pcard"><div class="imw"><a target="_self" class="im" href="{url(p='product', id=p['id'])}"><span class="ph" role="img" aria-label="{esc(p['name'])}" style="{bg(p['images_l'][0])}"></span>{ph2}</a>{qa}</div>''',
     "card: markup")

# ---------------------------------------------------------------- product page
swap('''    l, r = st.columns([1.05, 1])''',
     '''    st.markdown("<style>@media(max-width:700px){.block-container{padding-bottom:110px!important}}</style>", unsafe_allow_html=True)
    l, r = st.columns([1.05, 1])''', "product: mobile bottom padding")

swap('''        size = st.radio("Size", p["sizes_l"], index=None, horizontal=True)
        color = st.radio("Colour", p["colors_l"], index=None, horizontal=True)''',
     '''        with st.container(key="chips_size"):
            size = st.radio("Size", p["sizes_l"], index=None, horizontal=True)
        with st.container(key="chips_color"):
            color = st.radio("Colour", p["colors_l"], index=None, horizontal=True)''', "product: chips")

start_marker = '        if st.button("ADD TO CART", use_container_width=True, disabled=p["stock"] <= 0):'
end_marker = 'str(time.time()) + "-->", height=0)\n'
i = out.find(start_marker)
if i < 0 or out.count(start_marker) != 1:
    sys.exit("STOPPED: product page ADD TO CART block not found. No changes were made.")
j = out.find(end_marker, i)
if j < 0:
    sys.exit("STOPPED: end of the add-to-cart pop-up block not found. No changes were made.")
j += len(end_marker)

NEW_BUY = r'''        with st.container(key="buybar"):
            add_clicked = st.button("ADD TO CART  ·  " + money(p["price"]), use_container_width=True, disabled=p["stock"] <= 0, key="atc_btn")
        if add_clicked:
            if not size or not color:
                st.error("Select a size and a colour first.")
                st.toast("Select a size and a colour first.")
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
        wished = p["id"] in wish_ids()
        st.markdown(f'<a target="_self" class="cta ghost" href="{url(p="product", id=p["id"], wish=p["id"])}">{"♥ In your wishlist" if wished else "♡ Add to wishlist"}</a>', unsafe_allow_html=True)

        with st.expander("Fabric and care"):
            st.write(f"Fabric: {p['fabric'] or 'Cotton blend'}. Fit: {p['fit'] or 'Regular'}.")
            st.write("Machine wash cold with similar colours. Do not bleach. Tumble dry low. Iron on low heat, inside out.")
        with st.expander("Shipping and returns"):
            st.write(f"Delivery in 4–7 days. Shipping is {money(SHIP_FEE)}, free on orders above {money(FREE_SHIP_AT)}.")
            st.write("Returns and exchanges are accepted within 7 days of delivery.")
        with st.expander("Check delivery to your PIN code"):
            pin_in = st.text_input("PIN code", max_chars=6, key=f"pin_{p['id']}")
            if st.button("CHECK", key=f"pinb_{p['id']}"):
                if re.fullmatch(r"[1-9]\d{5}", pin_in.strip()):
                    d1, d2 = date.today() + timedelta(days=4), date.today() + timedelta(days=7)
                    st.success(f"Estimated delivery to {pin_in.strip()}: {d1:%d %b} to {d2:%d %b}. Cash on Delivery available.")
                else:
                    st.error("Enter a valid 6-digit PIN code.")
'''
out = out[:i] + NEW_BUY + out[j:]
log.append("product: buy bar + wishlist + accordions")

# ---------------------------------------------------------------- global add-to-cart pop-up
if not out.rstrip().endswith("components.html(FX_JS, height=0)"):
    sys.exit("STOPPED: the end of app.py is not what I expected. No changes were made.")
out = out.rstrip() + r'''

# ---- add-to-cart pop-up: runs on every page (product page and quick add)
_added = st.session_state.pop("_added", None)
if _added:
    _d = json.dumps({"name": _added["name"], "img": _added["img"], "cart": url(p="cart")}).replace("</", "<\\/")
    components.html("<script>(function(n){var P=window.parent;function go(){if(P.__sqFly){P.__sqFly(" + _d + ")}else if(n<40){n++;setTimeout(go,100)}}go()})(0)</script><!--" + str(time.time()) + "-->", height=0)
'''
log.append("global add-to-cart pop-up")

# ---------------------------------------------------------------- write
import ast
try:
    ast.parse(out)
except SyntaxError as e:
    sys.exit(f"STOPPED: the patched file would have a syntax error ({e}). No changes were made.")

shutil.copyfile(path, path + ".bak")
open(path, "w", encoding="utf-8", newline="\n").write(out)
print("Done. Backup saved as", path + ".bak")
for x in log:
    print(" +", x)
