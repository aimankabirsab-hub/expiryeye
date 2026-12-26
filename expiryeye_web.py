"""ExpiryEye web app. Run: python expiryeye_web.py  then open http://localhost:8000
Photo scanning: set the GEMINI_API_KEY environment variable."""
import base64, calendar, json, os, re, secrets, threading, urllib.request
from datetime import date
from email import policy
from email.parser import BytesParser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

FOLDER = os.path.dirname(os.path.abspath(__file__))
user = threading.local()          # each browser gets its own data file
lock = threading.Lock()
STATES = ("All", "Expired", "Expiring soon", "Safe")


# ---------- data ----------
def data_file():
    return os.path.join(FOLDER, f"expiryeye_{user.id}.json")

def load():
    data = {"items": [], "log": [], "days": 7, "remind": True, "next": 1}
    if os.path.exists(data_file()):
        with open(data_file()) as f:
            data.update(json.load(f))
    return data

def save(data):
    with open(data_file(), "w") as f:
        json.dump(data, f, indent=2)

def days_left(p):
    return (date.fromisoformat(p["expiry"]) - date.today()).days

def status(p, data):
    n = days_left(p)
    return "Expired" if n < 0 else "Expiring soon" if n <= data["days"] else "Safe"

def nice(iso):
    return date.fromisoformat(iso).strftime("%d %b %Y")

def when(p):
    n = days_left(p)
    if n == 0:
        return "Expires today"
    word = "day" if abs(n) == 1 else "days"
    return f"Expires in {n} {word}" if n > 0 else f"Expired {-n} {word} ago"

def use_order(items):
    """Products to use, most urgent first. Expired ones are left out."""
    return sorted((p for p in items if days_left(p) >= 0), key=lambda p: (p["expiry"], p["id"]))


# ---------- page pieces ----------
def card(body, extra=""):
    return f'<div class="card {extra}">{body}</div>'

def button(action, label, style="", ask="", **hidden):
    fields = "".join(f'<input type="hidden" name="{k}" value="{escape(str(v))}">' for k, v in hidden.items())
    confirm = f' onsubmit="return confirm(\'{ask}\')"' if ask else ""
    return f'<form method="post" action="/{action}" class="in"{confirm}>{fields}<button class="{style}">{label}</button></form>'

def item(p, data, actions=False, first=False):
    s = status(p, data)
    badge = f'<span class="badge {s.split()[0]}">{s}</span>'
    if first:
        badge = '<span class="badge use">Use first</span> ' + badge
    batch = f" &middot; Batch {escape(p['batch'])}" if p.get("batch") else ""
    body = (f"<div>{badge}</div><b>{escape(p['name'])}</b>{batch}<br>"
            f"<small>{escape(p['cat'] or 'Other products')} &middot; {nice(p['expiry'])}</small><br>"
            f"{when(p)}<br><small>Left: <b>{p['qty']}</b> / {p.get('total', p['qty'])}</small>")
    if actions:
        i = p["id"]
        body += (f"<br><a class='btn light' href='/edit?id={i}'>&#9998; Edit</a> "
                 f"<a class='btn light' href='/add?{escape(urlencode({'name': p['name'], 'cat': p['cat']}))}'>&#8801;+ Add batch</a> ")
        if s == "Expired":
            body += button("done", "Wasted", "red", "Mark as wasted?", id=i, type="Wasted")
        else:
            body += button("done", "&#10003; Consumed", id=i, type="Consumed")
    return card(body, "first" if first else "")

def product_form(action, values, label, hidden=""):
    v = lambda key: escape(str(values.get(key, "")))
    return (f"<form method='post' action='/{action}' class='card'>{hidden}"
            f"<label>Product name<input name='name' value='{v('name')}' required></label>"
            f"<label>Category<input name='cat' value='{v('cat')}' placeholder='Food, Medicine, Cosmetics...'></label>"
            f"<label>Batch number (optional)<input name='batch' value='{v('batch')}'></label>"
            f"<label>Quantity<input name='qty' type='number' min='1' value='{v('qty') or 1}' required></label>"
            f"<label>Expiry date<input name='expiry' type='date' value='{v('expiry')}' required></label>"
            f"<button class='wide'>{label}</button></form>")


# ---------- pages ----------
def home(data, q):
    states = [status(p, data) for p in data["items"]]
    cards = card(f"<h2>{len(states)}</h2>Total products")
    cards += "".join(card(f"<h2 class='{s.split()[0]}-text'>{states.count(s)}</h2>{s}") for s in STATES[1:])
    due = sorted((p for p in data["items"] if status(p, data) != "Safe"), key=lambda p: p["expiry"])
    alert = ""
    if due and data["remind"]:
        text = ", ".join(f"{p['name']} ({when(p).lower()})" for p in due)
        alert = card(f"&#128276; <b>Reminder:</b> <span id='due'>{escape(text)}</span>", "warn")
    order = use_order(data["items"])
    if order:
        p = order[0]
        top = card(f"<small>USE THIS PRODUCT FIRST</small><h2>{escape(p['name'])}</h2>{when(p)} &middot; {nice(p['expiry'])}", "first")
        rest = "".join(item(p, data) for p in order[1:3])
    else:
        top, rest = card("Nothing to use yet. Add a product."), ""
    return (f"<small>Welcome back &#128075;</small><h1>Expiry Overview</h1>{alert}{top}<div class='grid'>{cards}</div>"
            "<a class='btn' href='/add'>+ Add product</a> <a class='btn light' href='/scan'>Scan products</a>"
            + (f"<h3>Next in line <a href='/inventory'>See all</a></h3>{rest}" if rest else ""))

def inventory(data, q):
    search, state, cat = q.get("q", ""), q.get("state", "All"), q.get("cat", "")
    cats = sorted({p["cat"] for p in data["items"] if p["cat"]})
    chips = "".join(f"<a class='chip {'on' if s == state else ''}' href='/inventory?{escape(urlencode({'q': search, 'state': s, 'cat': cat}))}'>{s}</a>"
                    for s in STATES)
    options = "<option value=''>All categories</option>" + "".join(
        f"<option {'selected' if c == cat else ''}>{escape(c)}</option>" for c in cats)
    rows = sorted(data["items"], key=lambda p: (p["expiry"], p["id"]))
    rows = [p for p in rows if search.lower() in p["name"].lower()
            and state in ("All", status(p, data)) and cat in ("", p["cat"])]
    groups = {}
    for p in rows:
        groups.setdefault(p["name"].lower(), []).append(p)
    order = use_order(data["items"])
    first_id = order[0]["id"] if order else None
    out = ""
    for batches in groups.values():
        left = sum(p["qty"] for p in batches)
        word = "batch" if len(batches) == 1 else "batches"
        out += f"<h3>{escape(batches[0]['name'])} <small>{len(batches)} {word} &middot; {left} left</small></h3>"
        out += "".join(item(p, data, True, p["id"] == first_id) for p in batches)
    return ("<h1>My Inventory</h1><a class='btn' href='/add'>+ Add</a>"
            f"<form><input type='hidden' name='state' value='{escape(state)}'>"
            f"<input name='q' placeholder='Search by name...' value='{escape(search)}'>"
            f"<select name='cat' onchange='this.form.submit()'>{options}</select><button>Search</button></form>"
            f"<div>{chips}</div>" + (out or card("No products to show")))

def add_page(data, q):
    return "<h1>Add product</h1>" + product_form("add", q, "Save product")

def edit_page(data, q):
    p = next((p for p in data["items"] if str(p["id"]) == q.get("id")), None)
    if not p:
        return card("Product not found")
    hidden = f"<input type='hidden' name='id' value='{p['id']}'>"
    return ("<h1>Edit product</h1>" + product_form("edit", p, "Save changes", hidden)
            + button("delete", "Delete this product", "red", "Delete this product?", id=p["id"]))

SCAN_UI = """<div style="display:flex;gap:8px">
<button type="button" class="wide" id="t_first" onclick="tab('first')">Find use-first product</button>
<button type="button" class="wide light" id="t_one" onclick="tab('one')">Scan one date</button></div>
<div class="card"><p id="help">Line up 2 or more products with the expiry labels facing the camera.</p>
<label class="btn" style="display:block;text-align:center">&#128247; Take or upload a photo<input type="file" id="pic" accept="image/*" hidden onchange="send(this)"></label>
<p id="msg"></p></div><div id="out"></div>
<script>
let mode='first';
function tab(m){mode=m;for(const k of ['first','one'])document.getElementById('t_'+k).classList.toggle('light',k!=m);
document.getElementById('help').textContent=m=='one'?'Take a close, clear photo of one expiry date.':'Line up 2 or more products with the expiry labels facing the camera.';
document.getElementById('out').innerHTML=''}
async function send(input){
const file=input.files[0];if(!file)return;
const msg=document.getElementById('msg'),out=document.getElementById('out');
out.innerHTML='';msg.textContent='Reading dates...';input.disabled=true;
try{const img=await createImageBitmap(file),k=Math.min(1,1600/Math.max(img.width,img.height)),c=document.createElement('canvas');
c.width=img.width*k;c.height=img.height*k;c.getContext('2d').drawImage(img,0,0,c.width,c.height);
const f=new FormData();f.append('mode',mode);f.append('photo',await new Promise(r=>c.toBlob(r,'image/jpeg',.85)),'p.jpg');
const res=await fetch('/scan',{method:'POST',body:f});
out.innerHTML=new DOMParser().parseFromString(await res.text(),'text/html').getElementById('res').innerHTML;msg.textContent=''}
catch(e){msg.textContent='Could not scan. Please try again.'}
input.disabled=false;input.value=''}
</script>"""


def scan_page(data, q):
    return "<h1>Scan Products</h1>" + SCAN_UI

def layout(body, path="/"):
    tabs = (("/", "&#8962;", "Home"), ("/inventory", "&#9638;", "Inventory"), ("/scan", "&#8862;", "Scan"),
            ("/history", "&#8634;", "History"), ("/reports", "&#9783;", "Reports"))
    nav = "".join(f"<a class='{'on' if u == path else ''}' href='{u}'><b>{i}</b>{n}</a>" for u, i, n in tabs)
    return ('<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>ExpiryEye</title><style>{CSS}</style><header><a href='/'><span class='logo'>&#128065;</span> Expiry<span class='green'>Eye</span></a>"
            f"<a href='/settings'>&#9881;</a></header>{body}<nav>{nav}</nav><script>{SCRIPT}</script>")


# ---------- photo scanning (Gemini) ----------
PROMPT = """Find every product in the photo and read its EXPIRY date.
Reply with a JSON list: {"name": short product description, "read": the date text exactly as printed,
"expiry": "YYYY-MM-DD" or "", "box": [ymin, xmin, ymax, xmax] scaled 0-1000 around the product}.
Dates are day/month/year. Month and year only means the last day of that month.
Ignore manufacturing and packing dates. If two dates are printed, the later one is usually the expiry.
If only a shelf life is printed (e.g. best before 24 months), add it to the manufacturing date.
Never guess unreadable digits: use "" for expiry."""

def ask_gemini(photo):
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    body = {"contents": [{"parts": [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(photo).decode()}},
                                    {"text": PROMPT}]}],
            "generationConfig": {"responseMimeType": "application/json"}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"].strip()})
    with urllib.request.urlopen(req, timeout=40) as r:
        reply = json.load(r)
    return json.loads(reply["candidates"][0]["content"]["parts"][0]["text"])

def scan(photo, mode):
    wrap = lambda html: f'<div id="res">{html}</div>'
    try:
        items = ask_gemini(photo)
        for p in items:
            try:
                p["expiry"] = date.fromisoformat(p.get("expiry", "")).isoformat()
            except (ValueError, TypeError):
                p["expiry"] = ""
    except Exception as err:
        detail = f"{err} {err.read().decode(errors='replace')[:300]}" if hasattr(err, "read") else repr(err)
        print("Scan error:", detail, flush=True)
        return wrap(card("Scan failed: " + escape(detail)))
    if not items:
        return wrap(card("No product or date found. Try a closer, brighter photo."))
    if mode == "one":
        items = sorted(items, key=lambda p: not p["expiry"])[:1]
    items.sort(key=lambda p: p["expiry"] or "9999")
    today = date.today().isoformat()
    first = next((p for p in items if p["expiry"] >= today), None)
    boxes, rows = "", ""
    for i, p in enumerate(items):
        tag = "USE FIRST" if p is first else "EXPIRED" if p["expiry"] and p["expiry"] < today else ""
        color = "#be123c" if tag else "#16a34a"
        name = escape(str(p.get("name", "")))
        try:
            y1, x1, y2, x2 = [max(0, min(1000, float(v))) / 10 for v in p["box"]]
            boxes += (f'<div style="position:absolute;left:{x1}%;top:{y1}%;width:{x2-x1}%;height:{y2-y1}%;border:3px solid {color}">'
                      f'<span style="background:{color};color:#fff;font-size:12px;padding:2px">{i+1} {tag}</span></div>')
        except (KeyError, ValueError, TypeError):
            pass
        rows += card(f'<b style="color:{color}">{i+1}. {tag}</b><br>Read: {escape(str(p.get("read", "")))}'
                     f'<p>Product name<input name="name{i}" value="{name}" required></p>'
                     f'<p>Check the expiry date<input type="date" name="expiry{i}" value="{p["expiry"]}" required></p>')
    picture = (f'<div style="position:relative"><img style="width:100%;display:block" '
               f'src="data:image/jpeg;base64,{base64.b64encode(photo).decode()}">{boxes}</div>')
    return wrap(picture + f'<form method="post" action="/addall">{rows}<button class="wide">Add {len(items)} to inventory</button></form>')


# ---------- actions ----------
def read_product(form):
    name, qty = form["name"].strip(), int(form["qty"])
    date.fromisoformat(form["expiry"])
    if not name or qty < 1:
        raise ValueError
    return {"name": name, "cat": form.get("cat", "").strip(), "batch": form.get("batch", "").strip(),
            "qty": qty, "expiry": form["expiry"]}

def act(path, form, data):
    p = next((p for p in data["items"] if str(p["id"]) == form.get("id")), None)
    if path == "/add":
        new = read_product(form)
        data["items"].append({"id": data["next"], "total": new["qty"], **new})
        data["next"] += 1
    elif path == "/addall":
        new, i = [], 0
        while f"name{i}" in form:
            new.append(read_product({"name": form[f"name{i}"], "qty": "1", "expiry": form[f"expiry{i}"]}))
            i += 1
        for item_ in new:
            data["items"].append({"id": data["next"], "total": 1, **item_})
            data["next"] += 1
    elif path == "/edit" and p:
        new = read_product(form)
        p["total"] = max(new["qty"], p.get("total", p["qty"]))
        p.update(new)
    elif path == "/delete" and p:
        data["items"].remove(p)
    elif path == "/done" and p and form["type"] in ("Consumed", "Wasted"):
        expired = days_left(p) < 0
        if expired != (form["type"] == "Wasted"):
            raise ValueError
        used = p["qty"] if expired else 1      # consume one at a time; waste all that is left
        p.setdefault("total", p["qty"])
        p["qty"] -= used
        if p["qty"] == 0:
            data["items"].remove(p)
        data["log"].append({"name": p["name"], "qty": used, "type": form["type"], "date": date.today().isoformat()})
    elif path == "/settings":
        days = int(form["days"])
        if days < 1:
            raise ValueError
        data.update(days=days, remind="remind" in form)
    elif path == "/erase":
        data.update(items=[], log=[])
    save(data)
    return "/" if path in ("/settings", "/erase") else "/inventory"


# ---------- server ----------
class Handler(BaseHTTPRequestHandler):
    def identify(self):
        found = re.search(r"\buid=([0-9a-f]{32})\b", self.headers.get("Cookie", ""))
        user.id = found.group(1) if found else secrets.token_hex(16)

    def cookie(self):
        self.send_header("Set-Cookie", f"uid={user.id}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax")

    def send(self, body, code=200, path=""):
        out = layout(body, path).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.cookie()
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        self.identify()
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        page = PAGES.get(url.path)
        if not page:
            return self.send(card("Page not found"), 404)
        with lock:                                   # never read a half-written file
            data = load()
        self.send(page(data, q), path=url.path)

    def do_POST(self):
        self.identify()
        origin = self.headers.get("Origin")          # refuse forms sent by other websites
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(card("Blocked"), 403)
        length = int(self.headers.get("Content-Length", 0))
        if length > 15_000_000:
            return self.send(card("That photo is too large."), 413)
        body = self.rfile.read(length)
        if self.path == "/scan":
            head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
            parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                     for p in BytesParser(policy=policy.default).parsebytes(head + body).iter_parts()}
            return self.send(scan(parts.get("photo", b""), parts.get("mode", b"").decode()), path="/scan")
        try:
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            with lock:
                target = act(self.path, form, load())
        except (ValueError, KeyError):
            return self.send(card("Please check what you entered."), 400)
        self.send_response(303)
        self.send_header("Location", target)
        self.cookie()
        self.end_headers()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"Open http://localhost:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
