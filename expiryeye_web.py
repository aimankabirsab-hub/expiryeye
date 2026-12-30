"""ExpiryEye web app. Run: python expiryeye_web.py  then open http://localhost:8000
Photo scanning: set the GEMINI_API_KEY environment variable."""
import base64, calendar, json, os, re, secrets, threading, urllib.request
from datetime import date, timedelta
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
# Each browser gets its own data file
def data_file():
    return os.path.join(FOLDER, f"expiryeye_{user.id}.json")

# Permanent online storage (Upstash). Without it, a local file is used
def cloud(*command):
    req = urllib.request.Request(os.environ["UPSTASH_REDIS_REST_URL"], json.dumps(command).encode(),
                                 {"Authorization": "Bearer " + os.environ["UPSTASH_REDIS_REST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["result"]

# Move expired products out of the inventory and into History as wasted
def remove_expired(data):
    today = date.today().isoformat()          # dates like 2028-05-31 compare correctly as text
    expired = [p for p in data["items"] if p["expiry"] < today]
    for p in expired:
        data["items"].remove(p)
        data["log"].append({"name": p["name"], "qty": p["qty"], "type": "Wasted", "date": p["expiry"]})
    if expired:
        save(data)

# Read saved products
def load():
    data = {"items": [], "log": [], "days": 7, "remind": True, "next": 1}
    if "UPSTASH_REDIS_REST_URL" in os.environ:
        saved = cloud("GET", f"expiryeye:{user.id}")
        data.update(json.loads(saved) if saved else {})
    elif os.path.exists(data_file()):
        with open(data_file()) as f:
            data.update(json.load(f))
    remove_expired(data)
    return data

# Save products
def save(data):
    if "UPSTASH_REDIS_REST_URL" in os.environ:
        cloud("SET", f"expiryeye:{user.id}", json.dumps(data))
    else:
        with open(data_file(), "w") as f:
            json.dump(data, f, indent=2)

# Phone calendar link, so the phone reminds you even when the app is closed
def calendar_link(p, data):
    day = max(date.today(), date.fromisoformat(p["expiry"]) - timedelta(days=int(data["days"])))
    query = urlencode({"action": "TEMPLATE", "text": f"Use soon: {p['name']} (expires {nice(p['expiry'])})",
                       "dates": f"{day:%Y%m%d}/{day + timedelta(days=1):%Y%m%d}"})
    return escape("https://calendar.google.com/calendar/render?" + query)

# Expiry date minus today
def days_left(p):
    return (date.fromisoformat(p["expiry"]) - date.today()).days

# Expired, Expiring soon or Safe
def status(p, data):
    n = days_left(p)
    return "Expired" if n < 0 else "Expiring soon" if n <= data["days"] else "Safe"

# Show a date like 31 May 2028
def nice(iso):
    return date.fromisoformat(iso).strftime("%d %b %Y")

# Text such as "Expires in 5 days"
def when(p):
    n = days_left(p)
    if n == 0:
        return "Expires today"
    word = "day" if abs(n) == 1 else "days"
    return f"Expires in {n} {word}" if n > 0 else f"Expired {-n} {word} ago"

# Sort products: earliest expiry first
def use_order(items):
    """Products to use, most urgent first. Expired ones are left out."""
    return sorted((p for p in items if days_left(p) >= 0), key=lambda p: (p["expiry"], p["id"]))


# ---------- page pieces ----------
# A white box on the screen
def card(body, extra=""):
    return f'<div class="card {extra}">{body}</div>'

# A button that sends an action to the server
def button(action, label, style="", ask="", **hidden):
    fields = "".join(f'<input type="hidden" name="{k}" value="{escape(str(v))}">' for k, v in hidden.items())
    confirm = f' onsubmit="return confirm(\'{ask}\')"' if ask else ""
    return f'<form method="post" action="/{action}" class="in"{confirm}>{fields}<button class="{style}">{label}</button></form>'

# How one product looks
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
        if s != "Expired":
            body += f"<a class='btn light' target='_blank' href='{calendar_link(p, data)}'>&#128276; Remind me</a> "
        if s == "Expired":
            body += button("done", "Wasted", "red", "Mark as wasted?", id=i, type="Wasted")
        else:
            body += button("done", "&#10003; Consumed", id=i, type="Consumed")
            body += button("done", "Spoiled", "red", "Mark all of this as spoiled?", id=i, type="Spoiled")
    return card(body, "first" if first else "")

CATS = ("Other products", "Food and groceries", "Beverages", "Personal care and cosmetics",
        "Household cleaning products", "Baby products", "Medicines and first-aid supplies", "Supplements")

UNITS = """<label><input type="checkbox" name="separate" style="width:auto" onchange="units(this.form)"> Each unit has a different expiry date</label>
<div class="units"></div><script>
function units(f){const on=f.separate.checked,box=f.querySelector('.units'),old=[...box.querySelectorAll('input')].map(i=>i.value);
f.expiry.required=!on;f.expiry.closest('label').style.display=on?'none':'';box.innerHTML='';
if(on)for(let i=0;i<Math.min(+f.qty.value||0,100);i++){const l=document.createElement('label');
l.innerHTML='Unit '+(i+1)+' expiry<input type="date" name="unit'+i+'" required>';l.querySelector('input').value=old[i]||'';box.appendChild(l)}}
document.addEventListener('input',e=>{if(e.target.name=='qty'&&e.target.form.separate&&e.target.form.separate.checked)units(e.target.form)})
</script>"""

# Give the next batch number: B1, B2...
def next_batch(items, name):
    used = [int(p["batch"][1:]) for p in items if p["name"].lower() == name.lower()
            and re.fullmatch(r"B\d+", p.get("batch", ""))]
    return f"B{max(used, default=0) + 1}"

# Screen: Use-first list
def usefirst_page(data, q):
    rows = "".join(f"<h3>{n}</h3>" + item(p, data, True, n == 1) for n, p in enumerate(use_order(data["items"]), 1))
    return ("<h1>Use-First Priority</h1><p>Earliest expiry is at the top. Use from the top down.</p>"
            + (rows or card("Nothing to use yet. Add a product.")))

# Form to add or edit a product
def product_form(action, values, label, hidden=""):
    current = values.get("cat") or CATS[0]
    options = "".join(f"<option {'selected' if c == current else ''}>{escape(c)}</option>"
                      for c in (CATS if current in CATS else (current,) + CATS))
    v = lambda key: escape(str(values.get(key, "")))
    return (f"<form method='post' action='/{action}' class='card'>{hidden}"
            f"<label>Product name<input name='name' value='{v('name')}' required></label>"
            f"<label>Category<select name='cat'>{options}</select></label>"
            f"<label>Batch number (optional)<input name='batch' value='{v('batch')}' placeholder='Auto: B1, B2...'></label>"
            f"<label>Quantity<input name='qty' type='number' min='1' value='{v('qty') or 1}' required></label>"
            f"<label>Expiry date<input name='expiry' type='date' value='{v('expiry')}' required></label>"
            + (UNITS if action == "add" else "") + f"<button class='wide'>{label}</button></form>")


# ---------- pages ----------
# Screen: Home
def home(data, q):
    states = [status(p, data) for p in data["items"]]
    cards = card(f"<h2>{len(states)}</h2>Total products")
    gone = sum(x["type"] == "Wasted" for x in data["log"])    # expired ones already moved to History
    for label in STATES[1:]:
        total = states.count(label) + (gone if label == "Expired" else 0)
        box = card(f"<h2 class='{label.split()[0]}-text'>{total}</h2>{label}")
        cards += f"<a href='/history' style='text-decoration:none;color:inherit'>{box}</a>" if label == "Expired" else box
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
            "<a class='btn' href='/add'>+ Add product</a> <a class='btn light' href='/scan'>Scan products</a> <a class='btn light' href='/usefirst'>Use-first list</a>"
            + (f"<h3>Next in line</h3>{rest}" if rest else ""))

# Screen: Inventory with search and filters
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

# Screen: Add product
def add_page(data, q):
    return "<h1>Add product</h1>" + product_form("add", q, "Save product")

# Screen: Edit product
def edit_page(data, q):
    p = next((p for p in data["items"] if str(p["id"]) == q.get("id")), None)
    if not p:
        return card("Product not found")
    hidden = f"<input type='hidden' name='id' value='{p['id']}'>"
    return ("<h1>Edit product</h1>" + product_form("edit", p, "Save changes", hidden)
            + button("delete", "Delete this product", "red", "Delete this product?", id=p["id"]))

# FRONTEND: camera and photo upload (HTML + JavaScript)
SCAN_UI = """<div style="display:flex;gap:8px">
<button type="button" class="wide" id="t_first" onclick="tab('first')">Find use-first product</button>
<button type="button" class="wide light" id="t_one" onclick="tab('one')">Scan one date</button></div>
<div class="card"><p id="help">Line up 2 or more products with the expiry labels facing the camera.</p>
<label class="btn" style="display:block;text-align:center">&#128247; Take or upload a photo<input type="file" id="pic" accept="image/*" hidden onchange="pick(this)"></label>
<p><button type="button" class="wide" onclick="openCam()">&#127909; Live camera</button></p>
<div id="view" style="display:none"><video id="cam" autoplay playsinline muted style="width:100%;border-radius:10px"></video>
<button type="button" class="wide" onclick="snap()">Capture</button>
<p><button type="button" class="wide light" onclick="closeCam()">Close camera</button></p></div>
<p id="msg"></p></div><div id="out"></div>
<script>
let mode='first';
function tab(m){mode=m;for(const k of ['first','one'])document.getElementById('t_'+k).classList.toggle('light',k!=m);
document.getElementById('help').textContent=m=='one'?'Take a close, clear photo of one expiry date.':'Line up 2 or more products with the expiry labels facing the camera.';
document.getElementById('out').innerHTML=''}
let stream,busy=false;
async function openCam(){const msg=document.getElementById('msg'),cam=document.getElementById('cam');
closeCam();try{stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment',width:{ideal:1920},height:{ideal:1080}}});
cam.srcObject=stream;document.getElementById('view').style.display='block';await cam.play();msg.textContent='Hold steady, then tap Capture.';
document.getElementById('out').innerHTML=''}
catch(e){msg.textContent='Camera not available. Allow camera access, or upload a photo.'}}
function closeCam(){if(stream)stream.getTracks().forEach(t=>t.stop());stream=null;document.getElementById('view').style.display='none'}
function snap(){const cam=document.getElementById('cam');if(!cam.videoWidth)return;
const c=document.createElement('canvas');c.width=cam.videoWidth;c.height=cam.videoHeight;c.getContext('2d').drawImage(cam,0,0);
c.toBlob(b=>{closeCam();send(b)},'image/jpeg',.92)}
async function pick(input){const file=input.files[0];input.value='';if(file){closeCam();send(file)}}
async function send(file){
if(busy)return;
const msg=document.getElementById('msg'),out=document.getElementById('out');
out.innerHTML='';msg.textContent='Reading dates...';busy=true;
try{const img=await createImageBitmap(file),k=Math.min(1,2048/Math.max(img.width,img.height)),c=document.createElement('canvas');
c.width=img.width*k;c.height=img.height*k;c.getContext('2d').drawImage(img,0,0,c.width,c.height);
const f=new FormData();f.append('mode',mode);f.append('photo',await new Promise(r=>c.toBlob(r,'image/jpeg',.85)),'p.jpg');
const res=await fetch('/scan',{method:'POST',body:f});
out.innerHTML=new DOMParser().parseFromString(await res.text(),'text/html').getElementById('res').innerHTML;msg.textContent=''}
catch(e){msg.textContent='Could not scan. Please try again.'}
busy=false}
</script>"""


# Screen: Scan
def scan_page(data, q):
    return "<h1>Scan Products</h1>" + SCAN_UI

# Screen: History
def history(data, q):
    return "<h1>History</h1><p>Items you used up, and items that expired.</p>" + ("".join(
        card(f"<b>{escape(x['name'])}</b> x {x['qty']}<br>{'Expired' if x['type'] == 'Wasted' else x['type']} &middot; {nice(x['date'])}")
        for x in reversed(data["log"])) or card("Nothing here yet."))

# Screen: Reports
def reports(data, q):
    total, months = {"Consumed": 0, "Wasted": 0}, {}
    for x in data["log"]:
        kind = "Wasted" if x["type"] == "Spoiled" else x["type"]    # spoiled counts as waste
        total[kind] += x["qty"]
        months.setdefault(x["date"][:7], {"Consumed": 0, "Wasted": 0})[kind] += x["qty"]
    u, w = total["Consumed"], total["Wasted"]
    rate = round(100 * u / (u + w)) if u + w else 0
    boxes = "".join(card(f"<h2>{n}</h2><small>{t}</small>") for n, t in ((u, "Items used"), (w, "Items wasted"), (f"{rate}%", "Used in time")))
    rows = "".join(f"<p>{m}: used {v['Consumed']}, wasted {v['Wasted']}</p>" for m, v in sorted(months.items()))
    return f"<h1>Reports</h1><div class='grid three'>{boxes}</div>" + card("<b>Monthly summary</b>" + (rows or "<p>No activity yet.</p>"))

# Screen: Settings
def settings(data, q):
    allow = ("<p>Allow browser notifications for reminders. "
             "<button type='button' class='light' onclick=\"window.Notification?Notification.requestPermission().then(r=>alert('Notifications: '+r)):alert('Not supported in this browser')\">Allow</button><br>"
             "<small>Reminders appear only while the app is open.</small></p>")
    return ("<h1>Settings</h1><form method='post' action='/settings' class='card'>"
            f"<label>\"Expiring soon\" means within (days)<input name='days' type='number' min='1' value='{data['days']}' required></label>"
            f"<label class='row'>Show reminder notifications<input class='switch' type='checkbox' name='remind' {'checked' if data['remind'] else ''}></label>"
            f"{allow}<button class='wide'>Save settings</button></form>"
            + card("<b>&#128241; Your data</b><p>Saved separately for this browser. No account is needed. "
                   "It is not synced to other phones, and clearing browser data will lose access to it.</p>"
                   + button("erase", "Erase all data", "red", "Erase everything?")))

PAGES = {"/usefirst": usefirst_page, "/": home, "/inventory": inventory, "/add": add_page, "/edit": edit_page,
         "/scan": scan_page, "/history": history, "/reports": reports, "/settings": settings}

# FRONTEND: colours and design
CSS = """*{box-sizing:border-box}body{font-family:system-ui,sans-serif;background:#f4faf5;color:#10261a;max-width:480px;margin:auto;padding:0 14px 90px}
header{display:flex;justify-content:space-between;align-items:center;padding:12px 0;font-size:20px;font-weight:bold}
header a{text-decoration:none;color:#10261a}.logo{background:#16a34a;color:#fff;border-radius:10px;padding:4px 8px}.green{color:#16a34a}
h1{font-size:24px;margin:8px 0}h2{margin:4px 0}
.card{display:block;background:#fff;border:1px solid #dcebdf;border-radius:16px;padding:14px;margin:8px 0;overflow-wrap:anywhere}
.first{border:2px solid #c62828}.warn{background:#fff6e6;border-color:#f0c778}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}.grid .card{margin:0}.three{grid-template-columns:1fr 1fr 1fr}
input,select{width:100%;padding:11px;margin:4px 0 8px;border:1px solid #cfe0d3;border-radius:10px;font-size:16px}
button,.btn{background:#16a34a;color:#fff;border:1px solid #16a34a;border-radius:10px;padding:9px 12px;margin:3px 0;font-size:14px;display:inline-block;text-decoration:none}
.light{background:#fff;color:#16a34a}.red{background:#fff;color:#c62828;border-color:#c62828}.wide{width:100%}.in{display:inline}
.badge{display:inline-block;border-radius:20px;padding:2px 9px;font-size:11px;font-weight:bold;color:#fff;margin-bottom:6px}
.badge.use,.badge.Expired{background:#c62828}.badge.Expiring{background:#c56a00}.badge.Safe{background:#16a34a}
.Expired-text{color:#c62828}.Expiring-text{color:#c56a00}.Safe-text{color:#16a34a}
.chip{display:inline-block;border:1px solid #cfe0d3;background:#fff;border-radius:20px;padding:7px 12px;margin:3px;color:#10261a;text-decoration:none;font-size:14px}
.chip.on{background:#16a34a;color:#fff}.row{display:flex;justify-content:space-between;align-items:center}
.switch{appearance:none;width:44px;height:24px;border-radius:20px;background:#bbb;padding:0;position:relative}
.switch:checked{background:#16a34a}.switch:after{content:'';position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff}
.switch:checked:after{left:22px}
nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:#fff;border-top:1px solid #ddd}
nav a{flex:1;text-align:center;padding:8px 0;color:#667;text-decoration:none;font-size:12px}nav a b{display:block;font-size:20px}nav a.on{color:#16a34a}"""

SCRIPT = """const d=document.getElementById('due');
if(d&&window.Notification&&Notification.permission==='granted'&&!sessionStorage.getItem('told')){
try{new Notification('ExpiryEye reminder',{body:d.textContent});sessionStorage.setItem('told','1')}catch(e){}}"""

# Language menu: the app's own words in Indian languages, saved for every page
WORDS = {r[0]: r[1:] for r in (line.split("|") for line in """Home|ಮುಖಪುಟ|होम|హోమ్|முகப்பு
Inventory|ವಸ್ತುಗಳು|सामान|వస్తువులు|பொருட்கள்
My Inventory|ನನ್ನ ವಸ್ತುಗಳು|मेरा सामान|నా వస్తువులు|என் பொருட்கள்
Scan|ಸ್ಕ್ಯಾನ್|स्कैन|స్కాన్|ஸ்கேன்
History|ಇತಿಹಾಸ|इतिहास|చరిత్ర|வரலாறு
Reports|ವರದಿಗಳು|रिपोर्ट|నివేదికలు|அறிக்கைகள்
Settings|ಸೆಟ್ಟಿಂಗ್‌ಗಳು|सेटिंग|సెట్టింగ్‌లు|அமைப்புகள்
Expiry Overview|ಅವಧಿ ವಿವರ|एक्सपायरी जानकारी|గడువు వివరాలు|காலாவதி விவரம்
Total products|ಒಟ್ಟು ವಸ್ತುಗಳು|कुल सामान|మొత్తం వస్తువులు|மொத்த பொருட்கள்
Expired|ಅವಧಿ ಮುಗಿದಿದೆ|एक्सपायर हो गया|గడువు ముగిసింది|காலாவதியானது
Expiring soon|ಬೇಗ ಮುಗಿಯಲಿದೆ|जल्द एक्सपायर होगा|త్వరలో ముగుస్తుంది|விரைவில் காலாவதி
Safe|ಸುರಕ್ಷಿತ|सुरक्षित|సురక్షితం|பாதுகாப்பானது
Use first|ಮೊದಲು ಬಳಸಿ|पहले इस्तेमाल करें|ముందు వాడండి|முதலில் பயன்படுத்துங்கள்
+ Add product|+ ವಸ್ತು ಸೇರಿಸಿ|+ सामान जोड़ें|+ వస్తువు చేర్చండి|+ பொருள் சேர்
Add product|ವಸ್ತು ಸೇರಿಸಿ|सामान जोड़ें|వస్తువు చేర్చండి|பொருள் சேர்
+ Add|+ ಸೇರಿಸಿ|+ जोड़ें|+ చేర్చండి|+ சேர்
Scan products|ವಸ್ತುಗಳ ಸ್ಕ್ಯಾನ್|सामान स्कैन करें|వస్తువులు స్కాన్ చేయండి|பொருட்களை ஸ்கேன் செய்
Scan Products|ವಸ್ತುಗಳ ಸ್ಕ್ಯಾನ್|सामान स्कैन करें|వస్తువులు స్కాన్ చేయండి|பொருட்களை ஸ்கேன் செய்
Use-first list|ಮೊದಲು ಬಳಸುವ ಪಟ್ಟಿ|पहले इस्तेमाल की सूची|ముందు వాడే జాబితా|முதலில் பயன்படுத்தும் பட்டியல்
Find use-first product|ಮೊದಲು ಬಳಸುವ ವಸ್ತು|पहले क्या इस्तेमाल करें|ముందు ఏది వాడాలి|முதலில் எதைப் பயன்படுத்துவது
Scan one date|ಒಂದು ದಿನಾಂಕ ಸ್ಕ್ಯಾನ್|एक तारीख स्कैन करें|ఒక తేదీ స్కాన్|ஒரு தேதி ஸ்கேன்
📷 Take or upload a photo|📷 ಫೋಟೋ ತೆಗೆಯಿರಿ|📷 फोटो लें|📷 ఫోటో తీయండి|📷 படம் எடுங்கள்
🎥 Live camera|🎥 ಕ್ಯಾಮೆರಾ|🎥 कैमरा|🎥 కెమెరా|🎥 கேமரா
Capture|ಫೋಟೋ ತೆಗೆಯಿರಿ|फोटो खींचें|ఫోటో తీయండి|படம் பிடி
Product name|ವಸ್ತುವಿನ ಹೆಸರು|सामान का नाम|వస్తువు పేరు|பொருளின் பெயர்
Category|ವರ್ಗ|श्रेणी|వర్గం|வகை
Quantity|ಪ್ರಮಾಣ|मात्रा|పరిమాణం|அளவு
Expiry date|ಅವಧಿ ದಿನಾಂಕ|एक्सपायरी तारीख|గడువు తేదీ|காலாவதி தேதி
Save product|ಉಳಿಸಿ|सहेजें|భద్రపరచండి|சேமி
✓ Consumed|✓ ಬಳಸಿದೆ|✓ इस्तेमाल किया|✓ వాడాను|✓ பயன்படுத்தினேன்
Spoiled|ಹಾಳಾಗಿದೆ|खराब हो गया|పాడైంది|கெட்டுவிட்டது
✎ Edit|✎ ಬದಲಿಸಿ|✎ बदलें|✎ మార్చండి|✎ திருத்து
🔔 Remind me|🔔 ನೆನಪಿಸಿ|🔔 याद दिलाएँ|🔔 గుర్తు చేయండి|🔔 நினைவூட்டு
Search|ಹುಡುಕಿ|खोजें|వెతకండి|தேடு
All|ಎಲ್ಲಾ|सभी|అన్నీ|அனைத்தும்
Search by name...|ಹೆಸರಿನಿಂದ ಹುಡುಕಿ|नाम से खोजें|పేరుతో వెతకండి|பெயரால் தேடு
All categories|ಎಲ್ಲಾ ವರ್ಗಗಳು|सभी श्रेणियाँ|అన్ని వర్గాలు|அனைத்து வகைகள்
Other products|ಇತರೆ|अन्य सामान|ఇతర వస్తువులు|பிற பொருட்கள்
Food and groceries|ಆಹಾರ ಮತ್ತು ದಿನಸಿ|खाना और किराना|ఆహారం, కిరాణా|உணவு, மளிகை
Beverages|ಪಾನೀಯಗಳು|पेय|పానీయాలు|பானங்கள்
Personal care and cosmetics|ವೈಯಕ್ತಿಕ ಆರೈಕೆ|सौंदर्य सामान|సౌందర్య వస్తువులు|அழகு சாதனங்கள்
Household cleaning products|ಶುಚಿಗೊಳಿಸುವ ವಸ್ತುಗಳು|सफ़ाई का सामान|శుభ్రపరిచే వస్తువులు|சுத்தம் செய்யும் பொருட்கள்
Baby products|ಮಗುವಿನ ವಸ್ತುಗಳು|बच्चों का सामान|పిల్లల వస్తువులు|குழந்தை பொருட்கள்
Medicines and first-aid supplies|ಔಷಧಿಗಳು|दवाइयाँ|మందులు|மருந்துகள்
Supplements|ಪೂರಕಗಳು|सप्लीमेंट|సప్లిమెంట్లు|ஊட்டச்சத்து மாத்திரைகள்
No products to show|ಯಾವುದೇ ವಸ್ತುಗಳಿಲ್ಲ|कोई सामान नहीं|వస్తువులు లేవు|பொருட்கள் இல்லை
Nothing here yet.|ಇನ್ನೂ ಏನೂ ಇಲ್ಲ|अभी कुछ नहीं है|ఇంకా ఏమీ లేదు|இன்னும் எதுவும் இல்லை
Nothing to use yet. Add a product.|ಒಂದು ವಸ್ತು ಸೇರಿಸಿ|एक सामान जोड़ें|ఒక వస్తువు చేర్చండి|ஒரு பொருளைச் சேர்க்கவும்
No activity yet.|ಇನ್ನೂ ಚಟುವಟಿಕೆ ಇಲ್ಲ|अभी कोई गतिविधि नहीं|ఇంకా కార్యకలాపం లేదు|இன்னும் செயல்பாடு இல்லை
Line up 2 or more products with the expiry labels facing the camera.|2 ಅಥವಾ ಹೆಚ್ಚು ವಸ್ತುಗಳ ದಿನಾಂಕ ಕ್ಯಾಮೆರಾಗೆ ಕಾಣುವಂತೆ ಇಡಿ|2 या ज़्यादा सामान की तारीख कैमरे की ओर रखें|2 లేదా ఎక్కువ వస్తువుల తేదీలు కెమెరాకు కనిపించేలా ఉంచండి|2 அல்லது அதிக பொருட்களின் தேதி கேமராவுக்குத் தெரியும்படி வைக்கவும்
Take a close, clear photo of one expiry date.|ದಿನಾಂಕದ ಸ್ಪಷ್ಟ ಫೋಟೋ ಹತ್ತಿರದಿಂದ ತೆಗೆಯಿರಿ|तारीख की पास से साफ़ फोटो लें|తేదీని దగ్గరగా స్పష్టంగా ఫోటో తీయండి|தேதியை அருகில் தெளிவாகப் படம் எடுங்கள்
Reading dates...|ದಿನಾಂಕ ಓದಲಾಗುತ್ತಿದೆ|तारीख पढ़ी जा रही है|తేదీ చదువుతోంది|தேதி படிக்கப்படுகிறது
Close camera|ಕ್ಯಾಮೆರಾ ಮುಚ್ಚಿ|कैमरा बंद करें|కెమెరా మూసివేయండి|கேமராவை மூடு
Check the expiry date|ದಿನಾಂಕ ಪರಿಶೀಲಿಸಿ|तारीख जाँचें|తేదీ సరిచూడండి|தேதியைச் சரிபார்க்கவும்
Items you used up, and items that expired.|ಬಳಸಿದ ಮತ್ತು ಅವಧಿ ಮುಗಿದ ವಸ್ತುಗಳು|इस्तेमाल किए और एक्सपायर हुए सामान|వాడిన, గడువు ముగిసిన వస్తువులు|பயன்படுத்திய, காலாவதியான பொருட்கள்
Items used|ಬಳಸಿದವು|इस्तेमाल किए|వాడినవి|பயன்படுத்தியவை
Items wasted|ವ್ಯರ್ಥವಾದವು|बर्बाद हुए|వృథా అయినవి|வீணானவை
Used in time|ಸಮಯಕ್ಕೆ ಬಳಸಿದ್ದು|समय पर इस्तेमाल|సమయానికి వాడినవి|நேரத்தில் பயன்படுத்தியது
Monthly summary|ತಿಂಗಳ ಸಾರಾಂಶ|महीने का सार|నెలవారీ సారాంశం|மாதச் சுருக்கம்
Welcome back 👋|ಸ್ವಾಗತ 👋|स्वागत है 👋|స్వాగతం 👋|வரவேற்பு 👋
Next in line|ಮುಂದಿನದು|अगला|తదుపరిది|அடுத்தது
Batch number (optional)|ಬ್ಯಾಚ್ ಸಂಖ್ಯೆ|बैच नंबर|బ్యాచ్ నంబర్|தொகுதி எண்
Each unit has a different expiry date|ಪ್ರತಿಯೊಂದಕ್ಕೂ ಬೇರೆ ದಿನಾಂಕ|हर एक की अलग तारीख|ప్రతి దానికి వేరే తేదీ|ஒவ்வொன்றுக்கும் வேறு தேதி
Save settings|ಉಳಿಸಿ|सहेजें|భద్రపరచండి|சேமி
Erase all data|ಎಲ್ಲಾ ಅಳಿಸಿ|सब मिटाएँ|అన్నీ తొలగించు|அனைத்தையும் அழி
Expires today|ಇಂದು ಅವಧಿ ಮುಗಿಯುತ್ತದೆ|आज एक्सपायर होगा|ఈరోజు గడువు ముగుస్తుంది|இன்று காலாவதி
Expires in # days|# ದಿನಗಳಲ್ಲಿ ಅವಧಿ ಮುಗಿಯುತ್ತದೆ|# दिन में एक्सपायर होगा|# రోజుల్లో గడువు ముగుస్తుంది|# நாட்களில் காலாவதி
Spoiled ·|ಹಾಳಾಗಿದೆ ·|खराब ·|పాడైంది ·|கெட்டது ·
Consumed ·|ಬಳಸಿದೆ ·|इस्तेमाल ·|వాడారు ·|பயன்பட்டது ·
Expired ·|ಅವಧಿ ಮುಗಿದಿದೆ ·|एक्सपायर ·|గడువు ముగిసింది ·|காலாவதி ·
used #|ಬಳಸಿದ್ದು #|इस्तेमाल #|వాడినవి #|பயன்படுத்தியது #
wasted #|ವ್ಯರ್ಥ #|बर्बाद #|వృథా #|வீண் #
Left:|ಉಳಿದಿದೆ:|बाकी:|మిగిలింది:|மீதம்:
# left|# ಉಳಿದಿದೆ|# बाकी|# మిగిలింది|# மீதம்""".splitlines())}

LANG_UI = """<label style="display:block;margin:8px 0 90px">&#127760; Language
<select id="lang"><option value="">English</option><option value="0">ಕನ್ನಡ</option><option value="1">हिन्दी</option><option value="2">తెలుగు</option><option value="3">தமிழ்</option></select></label>
<script>
(()=>{const words=""" + json.dumps(WORDS) + """,pick=document.getElementById('lang');
const saved=(document.cookie.match(/(?:^|; )applang=([0-3])/)||[])[1]||'';pick.value=saved;
pick.onchange=()=>{document.cookie='applang='+pick.value+';max-age=31536000;path=/';location.reload()};
if(saved==='')return;
const list=Object.keys(words).filter(k=>/#|·|:$/.test(k)).map(k=>[new RegExp(k.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&').replace(/#/g,'(\\\\d+)'),'g'),words[k][saved]]);
function say(t){if(words[t])return words[t][saved];for(const [re,to] of list)t=t.replace(re,(m,x)=>to.replace('#',x));return t}
function swap(){document.querySelectorAll('[placeholder]').forEach(e=>{if(words[e.placeholder])e.placeholder=words[e.placeholder][saved]});
document.querySelectorAll('option').forEach(o=>{if(o.closest('#lang'))return;const t=o.text.trim();if(words[t]){o.value=o.value;o.setAttribute('value',o.value);o.textContent=words[t][saved]}});const walk=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);let n;
while(n=walk.nextNode()){const t=n.nodeValue.trim();
if(t&&!['SCRIPT','OPTION'].includes(n.parentNode.tagName)){const v=say(t);if(v!==t)n.nodeValue=n.nodeValue.replace(t,v)}}}
swap();new MutationObserver(swap).observe(document.body,{childList:true,subtree:true})})()
</script>"""


def layout(body, path="/"):
    tabs = (("/", "&#8962;", "Home"), ("/inventory", "&#9638;", "Inventory"), ("/scan", "&#8862;", "Scan"),
            ("/history", "&#8634;", "History"), ("/reports", "&#9783;", "Reports"))
    nav = "".join(f"<a class='{'on' if u == path else ''}' href='{u}'><b>{i}</b>{n}</a>" for u, i, n in tabs)
    return ('<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>ExpiryEye</title><style>{CSS}</style><header><a href='/'><span class='logo'>&#128065;</span> Expiry<span class='green'>Eye</span></a>"
            f"<a href='/settings'>&#9881;</a></header>{body}{LANG_UI}<nav>{nav}</nav><script>{SCRIPT}</script>")


# ---------- photo scanning (Gemini) ----------
PROMPT = """Find every product in the photo and read its date labels.
First search the whole label, including small print at the bottom, for a shelf-life sentence.
Reply with a JSON list: {"rule": that sentence copied word for word (such as "Use before 36 months from Mfg. Date") or "",
"name": short product description, "read": the date lines exactly as printed,
"expiry": printed expiry date or "", "mfg": manufacturing or packing date or "",
"months": shelf life in months from manufacture, or 0, "box": [ymin, xmin, ymax, xmax] scaled 0-1000}.
Dates are printed day/month/year. Write them as YYYY-MM-DD, or YYYY-MM if no day is printed.
Match each value with its label (Mfg, Pkd, Exp, Use before), even when labels and values are in separate columns.
A date labelled Mfg or Pkd is never the expiry. "Use before 36 months from Mfg" means months = 36 and expiry = "".
The open-jar symbol (such as 6M) means months after opening: ignore it.
Never guess unreadable digits: use "" instead."""

# Work out the expiry: use the printed date, else manufacturing date + shelf life
def find_expiry(p):
    def parts(text):
        nums = [int(n) for n in str(text).split("-")]
        return nums if len(nums) == 3 else nums + [0]
    try:
        rule = re.search(r"(\d+)\s*(month|year)", str(p.get("rule", "")), re.I)
        if rule and "open" not in p["rule"].lower():
            p["months"] = int(rule[1]) * (12 if rule[2].lower() == "year" else 1)
            # "36 months from Mfg": a lone date is the manufacturing date, not the expiry
            if not p.get("mfg") or p.get("expiry") == p.get("mfg"):
                p["mfg"], p["expiry"] = p.get("mfg") or p.get("expiry"), ""
        if p.get("expiry"):
            year, month, day = parts(p["expiry"])
        else:
            year, month, day = parts(p["mfg"])
            months = int(p["months"])
            if months <= 0:
                return ""
            year, month = divmod(year * 12 + month - 1 + months, 12)
            month += 1
        last = calendar.monthrange(year, month)[1]
        return date(year, month, min(day or last, last)).isoformat()
    except (KeyError, ValueError, TypeError):
        return ""

# Send the photo to the scanning service and get the dates
def ask_gemini(photo, model=None):
    model = model or os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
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

# Show the scanned dates so the user can check them
def scan(photo, mode):
    wrap = lambda html: f'<div id="res">{html}</div>'
    try:
        try:
            items = ask_gemini(photo)
        except (ValueError, OSError):   # garbled reply or busy model: try the faster one
            items = ask_gemini(photo, "gemini-3.5-flash-lite")
        for p in items:
            p["expiry"] = find_expiry(p)
    except Exception as err:
        detail = f"{err} {err.read().decode(errors='replace')[:300]}" if hasattr(err, "read") else repr(err)
        print("Scan error:", detail, flush=True)
        code = getattr(err, "code", 0)
        if code == 429:
            message = "Too many scans right now. Please wait a minute and try again."
        elif isinstance(err, ValueError):
            message = "Could not read the date. Take a closer, clearer photo and try again."
        else:
            message = "Scanning is not working right now. Please try again, or add the product by hand."
        return wrap(card(message + " <p><a class='btn light' href='/add'>Add by hand</a></p>"))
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
        rows += card(f'<b style="color:{color}">{i+1}. {tag}</b><br>Read: {escape(str(p.get("read", "")))} {escape(str(p.get("rule", "")))}'
                     f'<p>Product name<input name="name{i}" value="{name}" required></p>'
                     f'<p>Check the expiry date<input type="date" name="expiry{i}" value="{p["expiry"]}" required></p>')
    picture = (f'<div style="position:relative"><img style="width:100%;display:block" '
               f'src="data:image/jpeg;base64,{base64.b64encode(photo).decode()}">{boxes}</div>')
    return wrap(picture + f'<form method="post" action="/addall">{rows}<button class="wide">Add {len(items)} to inventory</button></form>')


# ---------- actions ----------
# Check what the user typed
def read_product(form):
    name, qty = form["name"].strip(), int(form["qty"])
    date.fromisoformat(form["expiry"])
    if not name or qty < 1:
        raise ValueError
    return {"name": name, "cat": form.get("cat", "").strip(), "batch": form.get("batch", "").strip(),
            "qty": qty, "expiry": form["expiry"]}

# Add, edit, delete or mark a product
def act(path, form, data):
    p = next((p for p in data["items"] if str(p["id"]) == form.get("id")), None)
    if path == "/add":
        if "separate" in form:
            count = int(form["qty"])
            if not 1 <= count <= 100:
                raise ValueError
            new = [read_product({**form, "qty": "1", "expiry": form[f"unit{i}"]}) for i in range(count)]
        else:
            new = [read_product(form)]
        for n in new:
            n["batch"] = n["batch"] if n["batch"] and len(new) == 1 else next_batch(data["items"], n["name"])
            data["items"].append({"id": data["next"], "total": n["qty"], **n})
            data["next"] += 1
    elif path == "/addall":
        new, i = [], 0
        while f"name{i}" in form:
            new.append(read_product({"name": form[f"name{i}"], "qty": "1", "expiry": form[f"expiry{i}"]}))
            i += 1
        for item_ in new:
            item_["batch"] = next_batch(data["items"], item_["name"])
            data["items"].append({"id": data["next"], "total": 1, **item_})
            data["next"] += 1
    elif path == "/edit" and p:
        new = read_product(form)
        p["total"] = max(new["qty"], p.get("total", p["qty"]))
        p.update(new)
    elif path == "/delete" and p:
        data["items"].remove(p)
    elif path == "/done" and p and form["type"] in ("Consumed", "Wasted", "Spoiled"):
        expired = days_left(p) < 0
        if form["type"] != "Spoiled" and expired != (form["type"] == "Wasted"):
            raise ValueError
        used = p["qty"] if form["type"] != "Consumed" else 1      # consume one at a time; waste all that is left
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
# The web server: receives requests and sends pages back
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
