import fnmatch, hmac, json, logging, os, re, shutil, threading, time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath
from flask import Flask, Response, jsonify, request

import diac as dm

MEDIA = Path(os.environ.get("MEDIA_DIR", "/media"))
if not MEDIA.exists() and Path("/data").exists():
    MEDIA = Path("/data")
CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
CONFIG.mkdir(parents=True, exist_ok=True)
VERSION = "0.2.0"
PORT = int(os.environ.get("PORT", "8766"))
AUTH = (os.environ.get("AUTH_USER", ""), os.environ.get("AUTH_PASS", ""))
SETTINGS_FILE, STATE_FILE = CONFIG / "settings.json", CONFIG / "state.json"
LOG_FILE, LOG_BACKUPS = CONFIG / "srt-fixer.log", 3
DEFAULTS = {"pattern": "*.ro.srt", "interval": 60, "watch": False, "backup": True,
            "work_folder": "", "watch_folder": "",
            "exclude": [], "diac_none": 1.5, "diac_complete": 20.0,
            "hook": False, "hook_delay": 60, "hook_tries": 5, "hook_maps": []}

SEDILA = str.maketrans("şţŞŢ", "șțȘȚ")
MOJIBAKE = "ºþªÞãÃ"
RO = "ăâîșțĂÂÎȘȚ"
CORRECT = "ăĂșțȘȚşţŞŢ"
CLASS_LABEL = {"none": "fără diacritice", "partial": "parțial", "complete": "complet", "empty": "prea puține cuvinte"}

lock = threading.Lock()
wake = threading.Event()
log = deque(maxlen=300)
status = {"last_scan": None}
job = {"name": "", "running": False, "stop": False, "stopped": False,
       "done": 0, "total": 0, "rows": [], "summary": ""}
watch_err = ""


class Fatal(Exception):
    pass


def load(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return dict(default) if isinstance(default, dict) else default


settings = {**DEFAULTS, **load(SETTINGS_FILE, {})}
state = load(STATE_FILE, {})


def save_settings():
    SETTINGS_FILE.write_text(json.dumps(settings))


file_log = logging.getLogger("srtfixer")
file_log.setLevel(logging.INFO)
file_log.propagate = False
file_log.addHandler(RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=LOG_BACKUPS, encoding="utf-8"))


def add_log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    log.appendleft(line)
    print(line, flush=True)
    file_log.info(line)


try:
    for _l in LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]:
        log.appendleft(_l)
except FileNotFoundError:
    pass


def resolve(rel):
    """Cale sigură în interiorul MEDIA."""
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


def decode_utf16(raw: bytes):
    """UTF-16 cu BOM, sau fără BOM dar cu structură clară."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if len(raw) > 8 and raw.count(b"\x00") > len(raw) // 4:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                t = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            if "-->" in t and all(ord(c) < 0x2800 for c in t):
                return t
    return None


def fix(raw: bytes) -> str:
    t16 = decode_utf16(raw)
    if t16 is not None:
        return t16.translate(SEDILA)
    try:
        text = raw.decode("utf-8-sig")
        if not any(c in text for c in CORRECT) and any(c in text for c in MOJIBAKE):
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


def row(p, state_label, info="", ex=""):
    path = rel_of(p) if isinstance(p, Path) else p
    job["rows"].append({"path": path, "state": state_label, "info": info, "ex": ex})


def find(base, bak=False):
    pat = settings["pattern"].lower()
    out = []
    for p in base.rglob("*"):
        n = p.name.lower()
        if bak:
            if not n.endswith(".srt.bak"):
                continue
            n = n[:-4]
        elif not n.endswith(".srt"):
            continue
        if p.is_file() and fnmatch.fnmatch(n, pat):
            out.append(p)
    return sorted(out)


def run_files(files, handle):
    job["total"] = len(files)
    for p in files:
        if job["stop"]:
            job["stopped"] = True
            add_log(f"Oprit de utilizator la {job['done']}/{job['total']}")
            return
        try:
            handle(p)
        except Fatal:
            raise
        except Exception as e:
            row(p, "eroare", str(e))
            add_log(f"EROARE  {rel_of(p)}: {e}")
        job["done"] += 1


def summarize(counts):
    return ", ".join(f"{v} {k}" for k, v in counts.items())


# ---------- encoding ----------

def encode_file(p, apply, use_state):
    st = p.stat()
    if time.time() - st.st_mtime < 10:
        return ("în scriere", "modificat acum câteva secunde; reîncearcă", "")
    key = str(p)
    if use_state and state.get(key) == st.st_mtime_ns:
        return None
    raw = p.read_bytes()
    text = fix(raw)
    if "\x00" in text:
        return ("stricat", "conține caractere NUL; folosește Recuperare din .bak", "")
    new = text.encode("utf-8")
    result = ("ok", "", "")
    if new != raw:
        if apply:
            bak = p.with_name(p.name + ".bak")
            if settings["backup"] and not bak.exists():
                bak.write_bytes(raw)
            p.write_bytes(new)
            result = ("reparat", "", sample(text))
        else:
            result = ("de reparat", "", sample(text))
    if apply or use_state:
        state[key] = p.stat().st_mtime_ns
    return result


def w_encoding(apply):
    def worker(base):
        files = find(base)
        counts = {}

        def handle(p):
            r = encode_file(p, apply, False)
            if r is None:
                return
            counts[r[0]] = counts.get(r[0], 0) + 1
            if r[0] != "ok":
                row(p, r[0], r[1], r[2])
                if r[0] == "reparat":
                    add_log(f"REPARAT  {rel_of(p)}  |  {r[2]}")

        run_files(files, handle)
        if apply:
            STATE_FILE.write_text(json.dumps(state))
        job["summary"] = f"{len(files)} fișiere verificate: " + (summarize(counts) or "nimic de raportat")
    return worker


# ---------- diacritice ----------

def w_diac(mode):
    def worker(base):
        files = find(base)
        counts, words, rs = {}, 0, None

        def handle(p):
            nonlocal rs, words
            if time.time() - p.stat().st_mtime < 10:
                row(p, "în scriere", "modificat acum câteva secunde; reîncearcă")
                return
            raw = p.read_bytes()
            text = fix(raw)
            if "\x00" in text:
                row(p, "stricat", "conține caractere NUL; folosește Recuperare din .bak")
                return
            lines = text.replace("\r\n", "\n").split("\n")
            idx = dm.text_line_indexes(lines)
            cls, r, m, _ = dm.classify(lines, idx, float(settings["diac_none"] or 1.5),
                                       float(settings["diac_complete"] or 20))
            label = CLASS_LABEL[cls]
            counts[label] = counts.get(label, 0) + 1
            info = f"{r:.1f}% cuvinte cu diacritice, {m:.2f}% si/in fără diacritice"
            samples = []
            if mode != "analyze" and cls in ("none", "partial"):
                if rs is None:
                    add_log("Încarc modelul de diacritice (la prima folosire se descarcă din Hugging Face)...")
                    try:
                        rs = dm.get_restorer()
                    except Exception as e:
                        raise Fatal(f"nu pot încărca modelul ({e})")
                new_text, ch, sk, samples = dm.process_text(text, rs, settings["exclude"])
                newb = new_text.translate(SEDILA).encode("utf-8")
                words += ch
                info += f" · {ch} cuvinte {'modificate' if mode == 'apply' else 'de modificat'}"
                if sk:
                    info += f", {sk} linii sărite"
                if mode == "apply" and newb != raw:
                    bak = p.with_name(p.name + ".bak")
                    if settings["backup"] and not bak.exists():
                        bak.write_bytes(raw)
                    p.write_bytes(newb)
                    label = f"scris (era: {label})"
                    add_log(f"DIACRITICE  {rel_of(p)}  |  {ch} cuvinte  {', '.join(samples)}")
            row(p, label, info, ", ".join(samples))

        run_files(files, handle)
        job["summary"] = (f"{len(files)} fișiere: " + summarize(counts)
                          + ("" if mode == "analyze" else f". Cuvinte {'modificate' if mode == 'apply' else 'de modificat'}: {words}"))
    return worker


# ---------- .bak ----------

def health(cur):
    if not cur.exists():
        return "lipsește"
    raw = cur.read_bytes()
    if b"\x00" in raw:
        return "stricat"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "stricat"
    return "ok" if fix(raw).encode("utf-8") == raw else "de reparat"


def w_bak(mode, only_broken):
    def worker(base):
        files = find(base, bak=True)
        counts = {}

        def bump(k):
            counts[k] = counts.get(k, 0) + 1

        def handle(b):
            cur = b.with_name(b.name[:-4])
            h = health(cur)
            if mode == "list":
                note = {"ok": ".bak poate fi șters", "de reparat": "mai are encoding/sedilă de reparat",
                        "stricat": "fișierul curent e stricat; recomand recuperarea",
                        "lipsește": "subtitrarea nu mai există"}[h]
                row(cur, "ok" if h == "ok" else h if h in ("stricat", "lipsește") else "de reparat", note)
                bump(h)
            elif mode == "restore":
                if only_broken and h not in ("stricat", "lipsește"):
                    row(cur, "sărit (fișier ok)")
                    bump("sărite")
                    return
                shutil.copyfile(b, cur)
                state.pop(str(cur), None)
                row(cur, "restaurat", f"era: {h}")
                add_log(f"RESTAURAT  {rel_of(cur)}  (era: {h})")
                bump("restaurate")
            else:
                if h == "ok":
                    b.unlink()
                    row(cur, "șters", ".bak șters")
                    bump("șterse")
                else:
                    row(cur, "păstrat", f"fișierul curent: {h}; .bak păstrat")
                    bump("păstrate")

        run_files(files, handle)
        if mode == "restore":
            STATE_FILE.write_text(json.dumps(state))
        job["summary"] = f"{len(files)} fișiere .bak: " + (summarize(counts) or "niciun fișier .bak găsit")
    return worker


# ---------- joburi ----------

def action_worker(action, d):
    only = bool(d.get("only_broken"))
    table = {
        "encoding_dry": ("Encoding · dry run", lambda: w_encoding(False)),
        "encoding": ("Encoding · reparare", lambda: w_encoding(True)),
        "diac_analyze": ("Diacritice · analiză", lambda: w_diac("analyze")),
        "diac_preview": ("Diacritice · previzualizare", lambda: w_diac("preview")),
        "diac_apply": ("Diacritice · aplicare", lambda: w_diac("apply")),
        "bak_list": ("Verificare .bak", lambda: w_bak("list", False)),
        "bak_restore": ("Recuperare din .bak", lambda: w_bak("restore", only)),
        "bak_delete": ("Ștergere .bak", lambda: w_bak("delete", False)),
    }
    if action not in table:
        return None
    return table[action][0], table[action][1]()


def run_worker(worker, folder):
    try:
        base = resolve(folder)
        add_log(f"{job['name']} în /{rel_of(base)}  (pattern {settings['pattern']})")
        worker(base)
        if job["stopped"]:
            job["summary"] += f" — oprit la {job['done']}/{job['total']}"
        add_log(f"{job['name']}: {job['summary']}")
    except Exception as e:
        job["summary"] = f"Eroare: {e}"
        add_log(f"EROARE  {job['name']}: {e}")
    finally:
        dm.release()
        status["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        job["running"] = False
        lock.release()


def watcher():
    global watch_err
    while True:
        wake.wait(timeout=max(10, int(settings["interval"])))
        wake.clear()
        if not settings["watch"] or not lock.acquire(blocking=False):
            continue
        try:
            base = resolve(settings["watch_folder"])
            watch_err = ""
            for p in find(base):
                try:
                    r = encode_file(p, True, True)
                except Exception as e:
                    add_log(f"MONITORIZARE eroare  {rel_of(p)}: {e}")
                    continue
                if r and r[0] == "reparat":
                    add_log(f"MONITORIZARE reparat  {rel_of(p)}  |  {r[2]}")
                elif r and r[0] == "stricat":
                    add_log(f"MONITORIZARE sărit (NUL)  {rel_of(p)}")
            STATE_FILE.write_text(json.dumps(state))
        except ValueError as e:
            if str(e) != watch_err:
                watch_err = str(e)
                add_log(f"MONITORIZARE: {e}")
        finally:
            lock.release()


# ---------- webhook Sonarr / Radarr / Bazarr ----------

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".srt"}
SEASON = re.compile(r"^(season|sezon|series|specials?|temporada|staffel|s\d+)\b", re.I)
pending = {}
pend_lock = threading.Lock()


def find_tail(tail, max_depth=4):
    root = MEDIA.resolve()
    k = len(tail)
    for dirpath, dirs, _ in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        depth = len(Path(dirpath).relative_to(root).parts)
        if depth >= max_depth:
            dirs[:] = []
        if depth >= k and [x.lower() for x in Path(dirpath).parts[-k:]] == tail:
            return Path(dirpath)
    return None


def map_path(p):
    """Cale primită de la Sonarr/Radarr/Bazarr -> folder din media (sau None)."""
    p = (p or "").replace("\\", "/").strip().rstrip("/")
    if not p:
        return None
    pp = PurePosixPath(p)
    if pp.suffix.lower() in VIDEO_EXT:
        pp = pp.parent
    s = str(pp)
    root = str(MEDIA.resolve())
    if s == root or s.startswith(root + "/"):
        try:
            return resolve(s[len(root):])
        except ValueError:
            pass
    for line in settings["hook_maps"]:
        if "=" not in line:
            continue
        frm, to = (x.strip() for x in line.split("=", 1))
        frm = frm.rstrip("/")
        if frm and (s == frm or s.startswith(frm + "/")):
            try:
                return resolve(to.strip("/") + "/" + s[len(frm):].lstrip("/"))
            except ValueError:
                pass
    parts = [x for x in pp.parts if x != "/"]
    for k in range(min(3, len(parts)), 0, -1):
        if k == 1 and len(parts) > 1 and SEASON.match(parts[-1]):
            continue
        hit = find_tail([x.lower() for x in parts[-k:]])
        if hit:
            return hit
    return None


def hook_paths(d):
    out = []
    s, m = d.get("series") or {}, d.get("movie") or {}
    files = ([d["episodeFile"]] if d.get("episodeFile") else []) + list(d.get("episodeFiles") or [])
    for f in files:
        if f.get("path"):
            out.append(f["path"])
        elif s.get("path") and f.get("relativePath"):
            out.append(s["path"].rstrip("/") + "/" + f["relativePath"])
    mf = d.get("movieFile") or {}
    if mf.get("path"):
        out.append(mf["path"])
    elif m.get("folderPath"):
        out.append(m["folderPath"])
    if not out and s.get("path"):
        out.append(s["path"])
    extra = d.get("path")
    out += extra if isinstance(extra, list) else ([extra] if extra else [])
    return out


def process_pending():
    now = time.time()
    with pend_lock:
        due = [k for k, v in pending.items() if v["due"] <= now]
    for k in due:
        if not lock.acquire(blocking=False):
            with pend_lock:
                if k in pending:
                    pending[k]["due"] = now + 15
            continue
        fixed, retry = 0, True
        try:
            folder = Path(k)
            files = find(folder) if folder.is_dir() else []
            retry = not files
            for p in files:
                try:
                    r = encode_file(p, True, True)
                except Exception as e:
                    add_log(f"HOOK eroare  {rel_of(p)}: {e}")
                    continue
                if r and r[0] == "reparat":
                    fixed += 1
                    add_log(f"HOOK reparat  {rel_of(p)}  |  {r[2]}")
                elif r and r[0] == "stricat":
                    add_log(f"HOOK sărit (NUL)  {rel_of(p)}")
                elif r and r[0] == "în scriere":
                    retry = True
            if files:
                STATE_FILE.write_text(json.dumps(state))
        finally:
            lock.release()
        with pend_lock:
            v = pending.get(k)
            if not v:
                continue
            v["tries"] += 1
            if retry and v["tries"] < int(settings["hook_tries"]):
                v["due"] = time.time() + int(settings["hook_delay"])
            else:
                pending.pop(k)
                rel = rel_of(Path(k))
                if retry:
                    add_log(f"HOOK: niciun subtitru {settings['pattern']} gata în /{rel} după {v['tries']} încercări")
                else:
                    add_log(f"HOOK gata: /{rel} ({fixed} reparate)")


def hook_loop():
    while True:
        time.sleep(3)
        try:
            process_pending()
        except Exception as e:
            add_log(f"HOOK eroare internă: {e}")


app = Flask(__name__)


@app.before_request
def check_auth():
    if AUTH[0] and AUTH[1]:
        a = request.authorization
        if not a or not hmac.compare_digest(a.username or "", AUTH[0]) \
                or not hmac.compare_digest(a.password or "", AUTH[1]):
            return Response("Autentificare necesară", 401, {"WWW-Authenticate": 'Basic realm="SRT Fixer"'})


PAGE = """<!doctype html><html lang="ro"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SRT Fixer</title>
<style>
:root{--bg:#fff;--fg:#1c1c1e;--card:#f3f4f6;--bd:#d1d5db;--ac:#2563eb;--bad:#b91c1c;--warn:#b45309;--good:#15803d}
@media(prefers-color-scheme:dark){:root{--bg:#16181d;--fg:#e5e7eb;--card:#20242b;--bd:#374151;--ac:#3b82f6;--bad:#f87171;--warn:#fbbf24;--good:#4ade80}}
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:980px;margin:0 auto;padding:16px}
h1{margin:0 0 6px;font-size:22px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:14px;margin-bottom:14px}
button{background:var(--ac);color:#fff;border:0;border-radius:6px;padding:8px 13px;cursor:pointer;margin:3px 6px 3px 0;font-size:14px}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--bd)}
button.danger{background:var(--bad)}
button:disabled{opacity:.45;cursor:not-allowed}
input[type=text],input[type=number],textarea{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:6px;padding:7px;max-width:100%}
label{display:inline-block;margin:4px 14px 4px 0}
pre{white-space:pre-wrap;font-size:13px;max-height:360px;overflow:auto;margin:8px 0 0}
.muted{opacity:.7;font-size:13px}
.step{border-top:1px solid var(--bd);padding-top:10px;margin-top:10px}
.step:first-of-type{border-top:0;margin-top:0;padding-top:0}
progress{width:100%;height:12px;margin:8px 0}
table{border-collapse:collapse;font-size:13px;width:100%}
th,td{border-bottom:1px solid var(--bd);padding:4px 6px;text-align:left;vertical-align:top;word-break:break-word}
.bad{color:var(--bad);font-weight:600}.warn{color:var(--warn);font-weight:600}.good{color:var(--good);font-weight:600}
details>summary{cursor:pointer;font-weight:600}
dialog{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:10px;width:min(520px,92vw);padding:16px}
dialog::backdrop{background:rgba(0,0,0,.45)}
.dir{padding:8px 10px;border-bottom:1px solid var(--bd);cursor:pointer}.dir:hover{background:var(--card)}
#dirs{max-height:300px;overflow:auto;border:1px solid var(--bd);border-radius:6px;margin:10px 0}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#111;color:#fff;padding:9px 16px;border-radius:8px;opacity:0;transition:opacity .3s;pointer-events:none}
</style></head><body>

<div class="card">
<h1>SRT Fixer <span class="muted" id="ver"></span></h1>
<div id="st">...</div>
<progress id="pg" style="display:none"></progress>
<button id="stopbtn" class="danger" style="display:none" onclick="stop()">Oprește</button>
<div class="muted" id="last"></div>
</div>

<div class="card"><b>Folder de lucru</b> <span class="muted">(folosit de toate butoanele de mai jos, recursiv)</span><br>
<input type="text" id="wf" readonly size="42" placeholder="/ (tot folderul media)" style="margin:8px 6px 8px 0">
<button class="sec" onclick="pick('wf')">Alege folder...</button>
<button class="sec" onclick="$('wf').value=''">Tot media</button>

<div class="step"><b>1. Encoding</b> <span class="muted">Windows-1250 / UTF-16 → UTF-8, sedilă → virgulă</span><br>
<button data-act onclick="run('encoding_dry')">Dry run</button>
<button data-act onclick="run('encoding','Repar encodingul fișierelor din {f}? Se păstrează .bak.')">Repară</button></div>

<div class="step"><b>2. Diacritice</b> <span class="muted">pentru subtitrări fără diacritice sau cu diacritice parțiale</span><br>
<button data-act onclick="run('diac_analyze')">Analiză rapidă</button>
<button data-act onclick="run('diac_preview')">Previzualizare</button>
<button data-act onclick="run('diac_apply','Adaug diacritice în fișierele fără sau cu diacritice parțiale din {f}? Se păstrează .bak.')">Aplică</button>
<details style="margin-top:6px"><summary>Opțiuni diacritice</summary>
<label>Fără diacritice: sub <input type="number" id="dn" step="0.5" min="0" style="width:70px"> % cuvinte</label>
<label>Complet: peste <input type="number" id="dc" step="1" min="1" style="width:70px"> %</label><br>
<label style="vertical-align:top">Cuvinte excluse (nume proprii, unul pe linie)</label>
<textarea id="exc" rows="3" cols="22"></textarea>
<button class="sec" onclick="save()">Salvează</button></details></div>

<div class="step"><b>3. Backup (.bak)</b> <span class="muted">originalul fiecărui fișier modificat</span><br>
<button data-act onclick="run('bak_list')">Verifică .bak</button>
<button data-act onclick="run('bak_restore','Înlocuiesc subtitrările din {f} cu originalele din .bak? Modificările făcute după backup se pierd.')">Recuperează din .bak</button>
<label><input type="checkbox" id="onlybroken"> doar fișierele stricate sau lipsă</label><br>
<button data-act class="sec" onclick="run('bak_delete','Șterg fișierele .bak din {f}, doar acolo unde subtitrarea curentă e ok?')">Șterge .bak (doar unde totul e ok)</button></div>
</div>

<div class="card"><b>Rezultate</b>
<button class="sec" style="float:right" onclick="clearWhat('results')">Șterge rezultate</button>
<div class="muted" id="rsum" style="margin:6px 0"></div>
<input type="text" id="fq" placeholder="Filtrează după nume sau stare..." size="34" oninput="lastKey='';poll(1)">
<div id="rtable" style="max-height:420px;overflow:auto;margin-top:8px"></div></div>

<div class="card"><details><summary>Integrare Sonarr / Radarr / Bazarr</summary><div style="margin-top:8px">
<label><input type="checkbox" id="hook"> Activează webhook</label>
<label>Așteaptă <input type="number" id="hdelay" min="5" style="width:70px"> s</label>
<label>Încercări <input type="number" id="htries" min="1" style="width:60px"></label><br>
<div class="muted">Adresa: <code id="hookurl"></code></div>
<label style="vertical-align:top">Mapări căi (cale la Sonarr/Radarr=folder față de media, una pe linie, ex. <code>/tv=TV Shows</code>)</label><br>
<textarea id="hmaps" rows="3" cols="40"></textarea><br>
<input type="text" id="tpath" size="40" placeholder="Cale de testat, ex. /tv/Columbo (1971)/Season 01">
<button class="sec" onclick="testPath()">Testează calea</button>
<button onclick="save()">Salvează</button>
<div class="muted" style="margin-top:6px"><b>Sonarr/Radarr:</b> Settings → Connect → + → Webhook; URL = adresa de mai sus, Method POST (dacă ai setat parolă, completează utilizatorul și parola); bifează On Import și On Upgrade. Subtitrarea poate apărea mai târziu (de exemplu de la Bazarr), de aceea aplicația reîncearcă de câteva ori. <b>Bazarr:</b> Settings → Subtitles → Custom Post-Processing, comanda <code>curl -s -G --data-urlencode "path={{subtitles}}" ADRESA</code> (verifică în Bazarr numele exact al variabilei). Webhook-ul face doar repararea encodingului.</div></div></details></div>

<div class="card"><details><summary>Setări</summary><div style="margin-top:8px">
<label>Pattern fișiere <input type="text" id="pattern" size="14"></label>
<label>Interval monitorizare (s) <input type="number" id="interval" min="10" style="width:80px"></label>
<label><input type="checkbox" id="backup"> Păstrează .bak</label><br>
<label><input type="checkbox" id="watch"> Monitorizare automată (doar encoding) în:</label>
<input type="text" id="wtf" readonly size="26" placeholder="/ (tot folderul media)">
<button class="sec" onclick="pick('wtf')">Alege...</button>
<button class="sec" onclick="$('wtf').value=''">Tot media</button><br>
<button onclick="save()">Salvează setările</button>
<div class="muted">Pentru o curățare unică a tuturor subtitrărilor, pune temporar pattern <code>*.srt</code>.</div></div></details></div>

<div class="card"><b>Jurnal</b> <a href="api/log" download="srt-fixer.log" class="muted">Descarcă</a> <button class="sec" style="float:right" onclick="clearWhat('log')">Șterge jurnal</button><pre id="log"></pre></div>

<dialog id="dlg"><b>Alege folder</b>
<div class="muted" id="crumb" style="margin-top:6px"></div><div id="dirs"></div><div class="muted" id="cnt"></div>
<div style="margin-top:12px"><button onclick="choose()">Alege acest folder</button><button class="sec" onclick="dlg.close()">Anulează</button></div>
</dialog>
<div id="toast"></div>

<script>
const $=id=>document.getElementById(id);
let target=null,cur='',lastKey='',loaded=false,pollT=null,lastJob=null;
function toast(t){const e=$('toast');e.textContent=t;e.style.opacity=1;clearTimeout(window._t);window._t=setTimeout(()=>e.style.opacity=0,2600)}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
async function api(url,body){
 const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
 const d=await r.json().catch(()=>({}));
 if(!r.ok){alert(d.error||'Eroare');return false}
 return true}
async function run(action,msg){
 if(msg&&!confirm(msg.replace('{f}','/'+$('wf').value)))return;
 if(await api('api/run',{action,folder:$('wf').value,only_broken:$('onlybroken').checked}))poll()}
async function stop(){
 $('stopbtn').disabled=true;$('stopbtn').textContent='Se oprește...';
 if(await api('api/stop'))toast('Oprire cerută: se termină fișierul curent');poll()}
async function clearWhat(w){await api('api/clear',{what:w});lastKey='';poll()}
async function save(){
 const ok=await api('api/settings',{pattern:$('pattern').value,interval:+$('interval').value||60,watch:$('watch').checked,
 backup:$('backup').checked,watch_folder:$('wtf').value,diac_none:+$('dn').value||1.5,diac_complete:+$('dc').value||20,
 hook:$('hook').checked,hook_delay:+$('hdelay').value||60,hook_tries:+$('htries').value||5,
 hook_maps:$('hmaps').value.split('\\n').map(s=>s.trim()).filter(Boolean),
 exclude:$('exc').value.split('\\n').map(s=>s.trim()).filter(Boolean)});
 if(ok)toast('Setări salvate ✓');poll()}

async function browse(path){
 const r=await fetch('api/browse?path='+encodeURIComponent(path));const d=await r.json();
 if(!r.ok){alert(d.error);return}
 cur=d.path;$('crumb').textContent='/'+d.path;
 $('cnt').textContent=d.srt+' fișiere .srt și '+d.bak+' fișiere .bak direct în acest folder';
 const box=$('dirs');box.innerHTML='';
 if(d.parent!==null){const u=document.createElement('div');u.className='dir';u.textContent='⬆ ..';u.onclick=()=>browse(d.parent);box.appendChild(u)}
 for(const n of d.dirs){const e=document.createElement('div');e.className='dir';e.textContent='📁 '+n;
  e.onclick=()=>browse(d.path?d.path+'/'+n:n);box.appendChild(e)}
 if(!d.dirs.length&&d.parent===null)box.textContent='Niciun subfolder'}
function pick(id){target=id;browse($(id).value||'');$('dlg').showModal()}
function choose(){$(target).value=cur;$('dlg').close()}

async function testPath(){
 const r=await fetch('api/mappath',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:$('tpath').value})});
 const d=await r.json();toast(d.folder===null?'Negăsit: adaugă o mapare de căi':'Găsit: /'+d.folder)}
function cls(s){
 if(/^(eroare|stricat|lipsește)/.test(s))return'bad';
 if(/^(de reparat|mai are|păstrat|în scriere|sărit|fără diacritice|parțial)/.test(s))return'warn';
 if(/^(ok|reparat|restaurat|scris|șters|complet)/.test(s))return'good';return''}

async function poll(fast){
 clearTimeout(pollT);
 let d;try{d=await (await fetch('api/state')).json()}catch(e){pollT=setTimeout(poll,4000);return}
 const j=d.job,S=d.settings;lastJob=j;
 if(!loaded){$('pattern').value=S.pattern;$('interval').value=S.interval;$('watch').checked=S.watch;$('backup').checked=S.backup;
  $('wf').value=S.work_folder;$('wtf').value=S.watch_folder;$('dn').value=S.diac_none;$('dc').value=S.diac_complete;
  $('exc').value=(S.exclude||[]).join('\\n');$('hook').checked=S.hook;$('hdelay').value=S.hook_delay;$('htries').value=S.hook_tries;
  $('hmaps').value=(S.hook_maps||[]).join('\\n');
  $('hookurl').textContent=location.origin+location.pathname.replace(/[^/]*$/,'')+'api/hook';loaded=true}
 let t;
 if(j.running)t=j.stop?'⏳ Se oprește după fișierul curent... ('+j.done+'/'+j.total+')':'▶ Rulează: '+j.name+' — '+j.done+'/'+j.total;
 else if(j.stopped)t='⏹ Oprit: '+j.name+' la '+j.done+'/'+j.total;
 else if(j.name)t='✔ Gata: '+j.name;
 else t=S.watch?'Monitorizare activă ('+S.pattern+' în /'+S.watch_folder+')':'Inactiv';
 if(d.pending.length&&!j.running)t+=' · Hook: '+d.pending.length+' folder(e) programat(e)';
 $('st').textContent=t;$('ver').textContent='v'+d.version;
 const pg=$('pg');pg.style.display=j.running?'':'none';pg.max=j.total||1;pg.value=j.done;
 const sb=$('stopbtn');sb.style.display=j.running?'':'none';sb.disabled=j.stop;sb.textContent=j.stop?'Se oprește...':'Oprește';
 document.querySelectorAll('button[data-act]').forEach(b=>b.disabled=j.running);
 $('last').textContent=d.status.last_scan?'Ultima operație terminată: '+d.status.last_scan:'';
 $('log').textContent=d.log.join('\\n');
 const q=$('fq').value.toLowerCase();
 const key=[j.name,j.done,j.total,j.running,j.stop,j.summary,j.rows.length,q].join('|');
 if(key!==lastKey){lastKey=key;
  $('rsum').textContent=j.summary;
  const rows=j.rows.filter(r=>!q||(r.path+' '+r.state).toLowerCase().includes(q));
  let h='<table><tr><th>Fișier</th><th>Stare</th><th>Detalii</th><th>Exemple</th></tr>';
  for(const r of rows.slice(0,1500))h+='<tr><td>'+esc(r.path)+'</td><td class="'+cls(r.state)+'">'+esc(r.state)+'</td><td>'+esc(r.info)+'</td><td>'+esc(r.ex)+'</td></tr>';
  if(rows.length>1500)h+='<tr><td colspan="4">... încă '+(rows.length-1500)+' rânduri (folosește filtrul)</td></tr>';
  $('rtable').innerHTML=rows.length?h+'</table>':'<span class="muted">Niciun rezultat.</span>'}
 pollT=setTimeout(poll,j.running?1000:4000)}
poll();
</script></body></html>"""


@app.get("/")
def index():
    return PAGE


@app.get("/api/state")
def api_state():
    with pend_lock:
        queue = [{"folder": rel_of(Path(k)), "in": max(0, int(v["due"] - time.time()))} for k, v in pending.items()]
    return jsonify(settings=settings, status=status, job=job, log=list(log), version=VERSION, pending=queue)


@app.route("/api/hook", methods=["GET", "POST"])
def api_hook():
    if not settings["hook"]:
        return jsonify(error="Integrarea webhook este dezactivată (activeaz-o în Setări)"), 403
    d = request.get_json(silent=True) or {}
    ev = d.get("eventType") or request.args.get("event", "")
    if ev == "Test":
        add_log("HOOK test primit")
        return jsonify(ok=True, test=True)
    if ev and ev not in ("Download", "Upgrade", "Rename"):
        return jsonify(ok=True, ignored=ev)
    paths = hook_paths(d) + request.args.getlist("path")
    queued, missing = [], []
    for p in paths:
        folder = map_path(p)
        if folder is None:
            missing.append(p)
            add_log(f"HOOK: nu găsesc în media folderul pentru {p}; adaugă o mapare de căi")
        elif str(folder) not in queued:
            queued.append(str(folder))
    with pend_lock:
        for k in queued:
            pending.setdefault(k, {"due": time.time() + int(settings["hook_delay"]), "tries": 0})
    for k in queued:
        add_log(f"HOOK {ev or 'cale'}: /{rel_of(Path(k))} programat peste {settings['hook_delay']}s")
    return jsonify(ok=True, queued=[rel_of(Path(k)) for k in queued], unresolved=missing), 202


@app.post("/api/mappath")
def api_mappath():
    f = map_path((request.get_json(silent=True) or {}).get("path"))
    return jsonify(folder=None if f is None else rel_of(f))


@app.get("/api/log")
def api_log():
    parts = []
    for f in [Path(f"{LOG_FILE}.{i}") for i in range(LOG_BACKUPS, 0, -1)] + [LOG_FILE]:
        if f.exists():
            parts.append(f.read_text(encoding="utf-8", errors="replace"))
    return Response("".join(parts), mimetype="text/plain; charset=utf-8")


@app.get("/api/browse")
def api_browse():
    try:
        p = resolve(request.args.get("path", ""))
        entries = list(p.iterdir())
    except (ValueError, PermissionError, OSError) as e:
        return jsonify(error=str(e)), 400
    dirs = sorted((d.name for d in entries if d.is_dir() and not d.name.startswith(".")), key=str.lower)
    names = [f.name.lower() for f in entries if f.is_file()]
    root = MEDIA.resolve()
    parent = None if p == root else rel_of(p.parent)
    return jsonify(path=rel_of(p), parent=parent, dirs=dirs,
                   srt=sum(n.endswith(".srt") for n in names), bak=sum(n.endswith(".srt.bak") for n in names))


@app.post("/api/run")
def api_run():
    d = request.get_json(silent=True) or {}
    folder = d.get("folder", settings["work_folder"])
    try:
        resolve(folder)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    w = action_worker(d.get("action"), d)
    if not w:
        return jsonify(error="Acțiune necunoscută"), 400
    if not lock.acquire(blocking=False):
        return jsonify(error="O altă operație rulează deja"), 409
    settings["work_folder"] = folder
    save_settings()
    job.update(name=w[0], running=True, stop=False, stopped=False, done=0, total=0, rows=[], summary="")
    threading.Thread(target=run_worker, args=(w[1], folder), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/stop")
def api_stop():
    if job["running"]:
        job["stop"] = True
    return jsonify(ok=True)


@app.post("/api/clear")
def api_clear():
    what = (request.get_json(silent=True) or {}).get("what")
    if what == "log":
        log.clear()
        for f in [LOG_FILE] + [Path(f"{LOG_FILE}.{i}") for i in range(1, LOG_BACKUPS + 1)]:
            try:
                f.write_text("") if f == LOG_FILE else f.unlink()
            except FileNotFoundError:
                pass
    elif what == "results" and not job["running"]:
        job.update(name="", stopped=False, done=0, total=0, rows=[], summary="")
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
    save_settings()
    add_log("Setări salvate")
    wake.set()
    return jsonify(ok=True)


if __name__ == "__main__":
    add_log(f"Pornit v{VERSION}. Folder media: {MEDIA}")
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=hook_loop, daemon=True).start()
    wake.set()
    app.run(host="0.0.0.0", port=PORT)
