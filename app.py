import json, os, threading, time, fnmatch
from collections import deque
from pathlib import Path
from flask import Flask, jsonify, request

import diac as dm

MEDIA = Path(os.environ.get("MEDIA_DIR", "/media"))
if not MEDIA.exists() and Path("/data").exists():  # compatibilitate cu vechiul mount /data
    MEDIA = Path("/data")
CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
CONFIG.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE, STATE_FILE = CONFIG / "settings.json", CONFIG / "state.json"
DEFAULTS = {"pattern": "*.ro.srt", "interval": 60, "watch": False, "backup": True,
            "work_folder": "", "watch_folder": "",
            "exclude": [], "diac_none": 1.5, "diac_complete": 20.0}

SEDILA = str.maketrans("şţŞŢ", "șțȘȚ")
MOJIBAKE = "ºþªÞãÃ"
RO = "ăâîșțĂÂÎȘȚ"
# Caractere care nu pot apărea într-un fișier cu mojibake cp1250->cp1252,
# deci dacă există, fișierul UTF-8 e deja corect (inclusiv varianta cu sedilă)
CORRECT = "ăĂșțȘȚşţŞŢ"

lock = threading.Lock()
wake = threading.Event()
log = deque(maxlen=300)
status = {"running": False, "last_scan": None, "last_summary": ""}


def load(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return dict(default) if isinstance(default, dict) else default


settings = {**DEFAULTS, **load(SETTINGS_FILE, {})}
state = load(STATE_FILE, {})


def add_log(msg):
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    log.appendleft(line)
    print(line, flush=True)


def resolve(rel):
    """Transformă un folder relativ la MEDIA într-o cale sigură (fără ieșire din MEDIA)."""
    root = MEDIA.resolve()
    p = (root / (rel or "").strip("/\\")).resolve()
    if p != root and root not in p.parents:
        raise ValueError("Folder în afara directorului media")
    if not p.is_dir():
        raise ValueError(f"Folderul nu există: /{rel}")
    return p


def rel_of(p):
    root = MEDIA.resolve()
    return "" if p == root else str(p.relative_to(root)).replace(os.sep, "/")


def fix(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8-sig")
        already_ok = any(c in text for c in CORRECT)  # diacritice românești deja corecte
        if not already_ok and any(c in text for c in MOJIBAKE):  # UTF-8 valid, dar stricat
            try:
                text = text.encode("cp1252").decode("cp1250")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    except UnicodeDecodeError:
        text = raw.decode("cp1250", errors="replace")
    return text.translate(SEDILA)


def sample(text):
    for line in text.splitlines():
        if any(c in line for c in RO):
            return line.strip()[:70]
    return ""


def scan(apply, use_state, folder):
    if not lock.acquire(blocking=False):
        return
    status["running"] = True
    changed = checked = 0
    try:
        base = resolve(folder)
        add_log(f"Scanare {'reală' if apply else 'dry run'} în /{rel_of(base)}  (pattern {settings['pattern']})")
        pat = settings["pattern"].lower()
        for p in base.rglob("*"):
            if not p.is_file() or not p.name.lower().endswith(".srt"):
                continue
            if not fnmatch.fnmatch(p.name.lower(), pat):
                continue
            try:
                st = p.stat()
                key = str(p)
                if time.time() - st.st_mtime < 10:
                    continue  # fișier încă în scriere
                if use_state and state.get(key) == st.st_mtime_ns:
                    continue
                checked += 1
                raw = p.read_bytes()
                text = fix(raw)
                new = text.encode("utf-8")
                if new != raw:
                    changed += 1
                    rel = rel_of(p)
                    if apply:
                        bak = p.with_name(p.name + ".bak")
                        if settings["backup"] and not bak.exists():
                            bak.write_bytes(raw)
                        p.write_bytes(new)
                        add_log(f"REPARAT  {rel}  |  {sample(text)}")
                    else:
                        add_log(f"DE REPARAT (dry run)  {rel}  |  {sample(text)}")
                if apply or use_state:
                    state[key] = p.stat().st_mtime_ns
            except Exception as e:
                add_log(f"EROARE  {p}: {e}")
        if apply or use_state:
            STATE_FILE.write_text(json.dumps(state))
        status["last_summary"] = (f"/{rel_of(base)}: {'reparate' if apply else 'de reparat'} "
                                  f"{changed} din {checked} verificate")
        if changed or not use_state:
            add_log(status["last_summary"])
    except Exception as e:
        add_log(f"EROARE  {e}")
    finally:
        status["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        status["running"] = False
        lock.release()


def watcher():
    while True:
        wake.wait(timeout=max(10, int(settings["interval"])))
        wake.clear()
        if settings["watch"] and not status["running"]:
            scan(apply=True, use_state=True, folder=settings["watch_folder"])


diac = {"running": False, "stop": False, "mode": "", "done": 0, "total": 0, "rows": [], "summary": ""}


def diac_job(mode, folder):
    """mode: analyze (fără model) | preview (cu model, fără scriere) | apply (scrie fișierele)."""
    if not lock.acquire(blocking=False):
        return
    status["running"] = True
    diac.update(running=True, stop=False, mode=mode, done=0, total=0, rows=[], summary="")
    rs = None
    counts = {}
    words = 0
    model_failed = ""
    try:
        base = resolve(folder)
        pat = settings["pattern"].lower()
        files = sorted(p for p in base.rglob("*") if p.is_file() and p.name.lower().endswith(".srt")
                       and fnmatch.fnmatch(p.name.lower(), pat))
        diac["total"] = len(files)
        add_log(f"Diacritice ({mode}) în /{rel_of(base)}: {len(files)} fișiere (pattern {settings['pattern']})")
        for p in files:
            if diac["stop"]:
                add_log("Diacritice: oprit de utilizator")
                break
            row = {"path": rel_of(p)}
            try:
                if time.time() - p.stat().st_mtime < 10:
                    row["cls"] = "busy"
                else:
                    raw = p.read_bytes()
                    text = fix(raw)
                    lines = text.replace("\r\n", "\n").split("\n")
                    idx = dm.text_line_indexes(lines)
                    cls, r, m, _ = dm.classify(lines, idx, float(settings["diac_none"] or 1.5),
                                               float(settings["diac_complete"] or 20))
                    row.update(cls=cls, r=round(r, 1), m=round(m, 2))
                    if mode != "analyze" and cls in ("none", "partial"):
                        if rs is None:
                            add_log("Încarc modelul de diacritice (la prima folosire se descarcă din Hugging Face)...")
                            try:
                                rs = dm.get_restorer()
                            except Exception as e:
                                raise RuntimeError(f"Model: nu pot încărca modelul ({e})")
                        new_text, ch, sk, samples = dm.process_text(text, rs, settings["exclude"])
                        new_text = new_text.translate(SEDILA)
                        row.update(changed=ch, skipped=sk, samples=samples)
                        words += ch
                        newb = new_text.encode("utf-8")
                        if mode == "apply" and newb != raw:
                            bak = p.with_name(p.name + ".bak")
                            if settings["backup"] and not bak.exists():
                                bak.write_bytes(raw)
                            p.write_bytes(newb)
                            row["written"] = True
                            add_log(f"DIACRITICE  {row['path']}  |  {ch} cuvinte  {', '.join(samples)}")
                    counts[cls] = counts.get(cls, 0) + 1
            except Exception as e:
                row.update(cls="error", err=str(e))
                add_log(f"EROARE diacritice  {p}: {e}")
                counts["error"] = counts.get("error", 0) + 1
                if str(e).startswith("Model:"):
                    model_failed = str(e)
            diac["rows"].append(row)
            diac["done"] += 1
            if model_failed:
                break
        names = {"none": "fără", "partial": "parțiale", "complete": "complete", "empty": "goale", "error": "erori"}
        diac["summary"] = (", ".join(f"{v} {names.get(k, k)}" for k, v in counts.items())
                           + (f". Cuvinte {'modificate' if mode == 'apply' else 'de modificat'}: {words}" if mode != "analyze" else ""))
        if model_failed:
            diac["summary"] = "Oprit: " + model_failed
        add_log(f"Diacritice ({mode}) gata: {diac['summary']}")
    except Exception as e:
        diac["summary"] = f"Eroare: {e}"
        add_log(f"EROARE diacritice  {e}")
    finally:
        dm.release()
        status["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        diac["running"] = False
        status["running"] = False
        lock.release()


app = Flask(__name__)

PAGE = """<!doctype html><html lang="ro"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SRT Fixer</title>
<style>
:root{--bg:#fff;--fg:#1c1c1e;--card:#f3f4f6;--bd:#d1d5db;--ac:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#16181d;--fg:#e5e7eb;--card:#20242b;--bd:#374151;--ac:#3b82f6}}
body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:900px;margin:0 auto;padding:20px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:16px;margin-bottom:16px}
button{background:var(--ac);color:#fff;border:0;border-radius:6px;padding:9px 14px;cursor:pointer;margin-right:6px}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--bd)}
input[type=text],input[type=number]{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:6px;padding:7px}
label{display:inline-block;margin:4px 14px 4px 0}
pre{white-space:pre-wrap;font-size:13px;max-height:420px;overflow:auto;margin:0}
.muted{opacity:.7;font-size:14px}
dialog{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:10px;width:min(520px,92vw);padding:16px}
dialog::backdrop{background:rgba(0,0,0,.45)}
.dir{padding:8px 10px;border-bottom:1px solid var(--bd);cursor:pointer}
.dir:hover{background:var(--card)}
#dirs{max-height:300px;overflow:auto;border:1px solid var(--bd);border-radius:6px;margin:10px 0}
table{border-collapse:collapse;font-size:13px;width:100%}
th,td{border-bottom:1px solid var(--bd);padding:4px 6px;text-align:left;vertical-align:top}
textarea{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:6px;padding:7px}
</style></head><body>
<h1>SRT Fixer</h1>
<div class="card"><b id="st">...</b><div class="muted" id="sum"></div></div>

<div class="card"><b>Folder de lucru</b> <span class="muted">(pentru butoanele de mai jos)</span><br>
<input type="text" id="wf" readonly size="40" placeholder="/ (tot folderul media)" style="margin:8px 6px 8px 0">
<button class="sec" onclick="pick('wf')">Alege folder...</button>
<button class="sec" onclick="wf.value=''">Tot media</button><br>
<button onclick="scan(false)">Dry run (doar listează)</button>
<button onclick="scan(true)">Repară acum</button>
<div class="muted" style="margin-top:8px">Rularea manuală ignoră istoricul și verifică din nou toate fișierele care se potrivesc cu pattern-ul, în folderul ales și subfolderele lui.</div>
</div>

<div class="card"><b>Adăugare diacritice</b> <span class="muted">(în folderul de lucru, fișierele care se potrivesc cu pattern-ul)</span>
<div class="muted" style="margin:6px 0">Pentru subtitrări fără diacritice sau cu diacritice parțiale. Întâi se repară encodingul, apoi se adaugă diacritice doar cuvintelor care nu au deja. Fișierele complete se sar, iar cuvintele cu majusculă în mijlocul propoziției (nume) rămân neatinse. Se păstrează .bak.</div>
<button onclick="diacRun('analyze')">1. Analiză rapidă</button>
<button onclick="diacRun('preview')">2. Previzualizare (dry run)</button>
<button onclick="diacRun('apply')">3. Aplică</button>
<button class="sec" onclick="diacStop()">Oprește</button>
<div style="margin-top:10px">
<label>Fără diacritice: sub <input type="number" id="dn" step="0.5" min="0" style="width:70px"> % cuvinte</label>
<label>Complet: peste <input type="number" id="dc" step="1" min="1" style="width:70px"> %</label><br>
<label style="vertical-align:top">Cuvinte excluse (nume proprii, unul pe linie)</label>
<textarea id="exc" rows="3" cols="22"></textarea>
<button class="sec" onclick="save()">Salvează</button>
</div>
<div class="muted" id="dprog" style="margin-top:8px"></div>
<div id="dtable" style="max-height:380px;overflow:auto;margin-top:6px"></div></div>

<div class="card"><b>Setări</b><br>
<label>Pattern fișiere <input type="text" id="pattern" size="14"></label>
<label>Interval verificare (s) <input type="number" id="interval" min="10" style="width:80px"></label>
<label><input type="checkbox" id="backup"> Păstrează .bak</label><br>
<label><input type="checkbox" id="watch"> Monitorizare automată în folderul:</label>
<input type="text" id="wtf" readonly size="26" placeholder="/ (tot folderul media)">
<button class="sec" onclick="pick('wtf')">Alege...</button>
<button class="sec" onclick="wtf.value=''">Tot media</button><br>
<button style="margin-top:8px" onclick="save()">Salvează setările</button>
<div class="muted">Pentru o curățare unică a tuturor subtitrărilor, pune temporar pattern <code>*.srt</code>.</div>
</div>

<div class="card"><b>Jurnal</b> <button class="sec" style="float:right" onclick="clearLog()">Șterge jurnal</button><pre id="log" style="margin-top:10px"></pre></div>

<dialog id="dlg">
<b>Alege folder</b>
<div class="muted" id="crumb" style="margin-top:6px"></div>
<div id="dirs"></div>
<div class="muted" id="cnt"></div>
<div style="margin-top:12px">
<button onclick="choose()">Alege acest folder</button>
<button class="sec" onclick="dlg.close()">Anulează</button>
</div>
</dialog>

<script>
let target=null, cur='';
async function browse(path){
 const r=await fetch('api/browse?path='+encodeURIComponent(path));
 const d=await r.json();
 if(!r.ok){alert(d.error);return}
 cur=d.path;
 crumb.textContent='/'+d.path;
 cnt.textContent=d.srt+' fișiere .srt direct în acest folder';
 dirs.innerHTML='';
 if(d.parent!==null){const u=document.createElement('div');u.className='dir';u.textContent='⬆ ..';u.onclick=()=>browse(d.parent);dirs.appendChild(u)}
 for(const n of d.dirs){const e=document.createElement('div');e.className='dir';e.textContent='📁 '+n;
  e.onclick=()=>browse(d.path?d.path+'/'+n:n);dirs.appendChild(e)}
 if(!d.dirs.length&&d.parent===null){dirs.textContent='Niciun subfolder'}
}
function pick(id){target=id;browse(document.getElementById(id).value||'');dlg.showModal()}
function choose(){document.getElementById(target).value=cur;dlg.close()}

async function refresh(){
 const d=await (await fetch('api/status')).json();
 st.textContent=d.running?'Se rulează...':(d.settings.watch?'Monitorizare activă ('+d.settings.pattern+' în /'+d.settings.watch_folder+')':'Monitorizare oprită');
 sum.textContent=(d.last_scan?'Ultima verificare: '+d.last_scan+'. ':'')+d.last_summary;
 log.textContent=d.log.join('\\n');
 if(!window.loaded){for(const k of ['pattern','interval'])document.getElementById(k).value=d.settings[k];
  for(const k of ['watch','backup'])document.getElementById(k).checked=d.settings[k];
  wf.value=d.settings.work_folder;wtf.value=d.settings.watch_folder;
  dn.value=d.settings.diac_none;dc.value=d.settings.diac_complete;exc.value=(d.settings.exclude||[]).join('\\n');window.loaded=1}
}
async function post(url,body){
 const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
 if(!r.ok){const d=await r.json();alert(d.error||'Eroare')}
 refresh()}
function scan(apply){
 if(apply&&!confirm('Repar fișierele '+pattern.value+' din /'+wf.value+' ?'))return;
 post('api/scan',{apply,folder:wf.value})}
function clearLog(){post('api/clear')}
function save(){post('api/settings',{pattern:pattern.value,interval:+interval.value,watch:watch.checked,
 backup:backup.checked,watch_folder:wtf.value,diac_none:+dn.value||1.5,diac_complete:+dc.value||20,
 exclude:exc.value.split('\\n').map(s=>s.trim()).filter(Boolean)})}
function diacRun(mode){
 if(mode==='apply'&&!confirm('Adaug diacritice în fișierele fără diacritice sau cu diacritice parțiale din /'+wf.value+' ? Se păstrează .bak.'))return;
 post('api/diac',{mode,folder:wf.value})}
function diacStop(){post('api/diac/stop')}
const CL={none:'fără diacritice',partial:'parțial',complete:'complet (sărit)',empty:'prea puține cuvinte',busy:'în scriere',error:'eroare'};
const ML={analyze:'analiză',preview:'previzualizare',apply:'aplicare'};
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
let lastDiac='';
async function refreshDiac(){
 const d=await (await fetch('api/diac')).json();
 dprog.textContent=d.mode?((d.running?'Se rulează ('+ML[d.mode]+'): ':'Ultima rulare ('+ML[d.mode]+'): ')+d.done+' / '+d.total+' fișiere. '+d.summary):'';
 const key=d.mode+'|'+d.done+'|'+d.running+'|'+d.total+'|'+d.summary;
 if(key===lastDiac)return;lastDiac=key;
 let h='<table><tr><th>Fișier</th><th>Stare</th><th>% cuv. cu diacritice</th><th>% lipsă (si/in)</th><th>Cuvinte modificate</th><th>Exemple</th></tr>';
 for(const r of d.rows){h+='<tr><td>'+esc(r.path)+'</td><td>'+(CL[r.cls]||r.cls)+'</td><td>'+(r.r??'')+'</td><td>'+(r.m??'')+'</td><td>'+(r.changed??'')+(r.skipped?' ('+r.skipped+' linii sărite)':'')+(r.written?' ✔':'')+'</td><td>'+esc((r.samples||[]).join(', ')||r.err||'')+'</td></tr>'}
 dtable.innerHTML=h+'</table>'}
setInterval(refreshDiac,2000);refreshDiac();
setInterval(refresh,2000);refresh();
</script></body></html>"""


@app.get("/")
def index():
    return PAGE


@app.get("/api/status")
def api_status():
    return jsonify({**status, "settings": settings, "log": list(log)})


@app.get("/api/browse")
def api_browse():
    try:
        p = resolve(request.args.get("path", ""))
        entries = list(p.iterdir())
    except (ValueError, PermissionError, OSError) as e:
        return jsonify(error=str(e)), 400
    dirs = sorted((d.name for d in entries if d.is_dir() and not d.name.startswith(".")), key=str.lower)
    srt = sum(1 for f in entries if f.is_file() and f.name.lower().endswith(".srt"))
    root = MEDIA.resolve()
    parent = None if p == root else rel_of(p.parent)
    return jsonify(path=rel_of(p), parent=parent, dirs=dirs, srt=srt)


@app.post("/api/scan")
def api_scan():
    d = request.get_json(silent=True) or {}
    folder = d.get("folder", settings["work_folder"])
    try:
        resolve(folder)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    settings["work_folder"] = folder
    SETTINGS_FILE.write_text(json.dumps(settings))
    threading.Thread(target=scan, args=(bool(d.get("apply")), False, folder), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/diac")
def api_diac():
    d = request.get_json(silent=True) or {}
    mode = d.get("mode")
    folder = d.get("folder", settings["work_folder"])
    if mode not in ("analyze", "preview", "apply"):
        return jsonify(error="Mod necunoscut"), 400
    try:
        resolve(folder)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    if status["running"]:
        return jsonify(error="O altă operație rulează deja"), 409
    settings["work_folder"] = folder
    SETTINGS_FILE.write_text(json.dumps(settings))
    threading.Thread(target=diac_job, args=(mode, folder), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/diac")
def api_diac_state():
    return jsonify(diac)


@app.post("/api/diac/stop")
def api_diac_stop():
    diac["stop"] = True
    return jsonify(ok=True)


@app.post("/api/clear")
def api_clear():
    log.clear()
    status["last_summary"] = ""
    return jsonify(ok=True)


@app.post("/api/settings")
def api_settings():
    d = request.get_json(silent=True) or {}
    if "watch_folder" in d:
        try:
            resolve(d["watch_folder"])
        except ValueError as e:
            return jsonify(error=str(e)), 400
    for k in DEFAULTS:
        if k in d:
            settings[k] = d[k]
    SETTINGS_FILE.write_text(json.dumps(settings))
    add_log(f"Setări salvate: {settings}")
    wake.set()
    return jsonify(ok=True)


if __name__ == "__main__":
    add_log(f"Pornit. Folder media: {MEDIA}")
    threading.Thread(target=watcher, daemon=True).start()
    wake.set()
    app.run(host="0.0.0.0", port=8765)
