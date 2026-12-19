"""Adăugare diacritice românești în subtitrări, cu modelul tiny-ro-diacritics."""
import gc, os, re, sys

STRIP = str.maketrans("ăâîșțşţĂÂÎȘȚŞŢ", "aaistst" "AAISTST")
DIAC = set("ăâîșțşţĂÂÎȘȚŞŢ")
TOKEN = re.compile(r"(?P<tag><[^>]*>|\{[^}]*\})|(?P<w>[^\W\d_]+)")
TAGS = re.compile(r"<[^>]*>|\{[^}]*\}")
QUOTES = " \"“”„«»'’‘-–—*♪#"
MODEL_DIR = os.environ.get("MODEL_DIR", "/config/model")
MODEL_REPO = "Helios-Live/tiny-ro-diacritics"
_rs = None


def ensure_model():
    """Descarcă modelul (~11 MB) la prima folosire, în MODEL_DIR (volumul /config)."""
    if not os.path.exists(os.path.join(MODEL_DIR, "tiny_diacritics.py")):
        from huggingface_hub import snapshot_download
        print("Descarc modelul de diacritice...", flush=True)
        snapshot_download(MODEL_REPO, local_dir=MODEL_DIR)


def get_restorer():
    """Încarcă modelul o singură dată (la prima folosire)."""
    global _rs
    if _rs is None:
        ensure_model()
        sys.path.insert(0, MODEL_DIR)
        cwd = os.getcwd()
        os.chdir(MODEL_DIR)
        try:
            from tiny_diacritics import Restorer
            _rs = Restorer()
        finally:
            os.chdir(cwd)
    return _rs


def release():
    """Eliberează memoria după job."""
    global _rs
    _rs = None
    gc.collect()


def text_line_indexes(lines):
    """Indicii liniilor de replică (fără numerotare și timpi)."""
    return [i for i, l in enumerate(lines)
            if l.strip() and "-->" not in l and not l.strip().isdigit()]


def words_of(line):
    return [m.group("w") for m in TOKEN.finditer(line) if m.group("w")]


def classify(lines, idx, t_none=1.5, t_complete=20.0):
    """Întoarce (clasă, % cuvinte cu diacritice, % cuvinte 'si'/'in' fără diacritice, total)."""
    total = dia = miss = 0
    for i in idx:
        for w in words_of(lines[i]):
            total += 1
            if any(c in DIAC for c in w):
                dia += 1
            elif w.lower() in ("si", "in"):
                miss += 1
    if total < 30:
        return "empty", 0.0, 0.0, total
    r, m = 100 * dia / total, 100 * miss / total
    if r < t_none:
        return "none", r, m, total
    if r >= t_complete and m < 0.3:
        return "complete", r, m, total
    return "partial", r, m, total


def detect_names(lines):
    """Cuvinte scrise cu majusculă în mijlocul propoziției și niciodată cu litere mici în fișier."""
    cap, low = set(), set()
    for line in lines:
        for m in TOKEN.finditer(line):
            w = m.group("w")
            if not w or len(w) < 2:
                continue
            key = w.translate(STRIP).lower()
            if w.islower():
                low.add(key)
            elif w[0].isupper() and w[1:].islower():
                before = TAGS.sub("", line[:m.start()]).rstrip(QUOTES)
                if before and before[-1] not in ".!?…:":
                    cap.add(key)
    return cap - low


def prepare(line):
    """Fără diacritice; cuvintele scrise cu MAJUSCULE devin litere mici (modelul le restaurează mai bine)."""
    s = line.translate(STRIP)
    return TOKEN.sub(lambda m: m.group().lower()
                     if m.group("w") and len(m.group()) > 1 and m.group().isupper() else m.group(), s)


def run_model(rs, lines):
    out = rs("\n".join(lines)).split("\n")
    if len(out) != len(lines):  # modelul nu a păstrat liniile: linie cu linie
        out = [rs(l) if l.strip() else l for l in lines]
    return out


def merge(orig, prep, out, names):
    """Aplică rezultatul modelului doar cuvintelor fără diacritice și care nu sunt nume.
    Întoarce (linie, nr. cuvinte schimbate, exemple) sau None dacă linia nu e sigură."""
    if out.translate(STRIP) != prep:  # modelul a schimbat altceva decât diacriticele
        return None
    ow = [m for m in TOKEN.finditer(orig) if m.group("w")]
    nw = [m.group("w") for m in TOKEN.finditer(out) if m.group("w")]
    if len(ow) != len(nw):
        return None
    res, last, changed, samples = [], 0, 0, []
    for m, cand in zip(ow, nw):
        w = m.group("w")
        new = w
        if not any(c in DIAC for c in w) and w.translate(STRIP).lower() not in names:
            new = cand.upper() if (len(w) > 1 and w.isupper()) else cand
        if new != w:
            changed += 1
            if len(samples) < 3:
                samples.append(f"{w}→{new}")
        res.append(orig[last:m.start()])
        res.append(new)
        last = m.end()
    res.append(orig[last:])
    return "".join(res), changed, samples


def process_text(text, rs, exclude=()):
    """Întoarce (text nou, cuvinte schimbate, linii sărite, exemple)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    idx = text_line_indexes(lines)
    orig = [lines[i] for i in idx]
    names = detect_names(orig) | {x.translate(STRIP).lower() for x in exclude if x}
    prep = [prepare(l) for l in orig]
    out = run_model(rs, prep)
    changed = skipped = 0
    samples = []
    for i, o, p, g in zip(idx, orig, prep, out):
        r = merge(o, p, g, names)
        if r is None:
            skipped += 1
            continue
        lines[i] = r[0]
        changed += r[1]
        samples += [s for s in r[2] if len(samples) < 3]
    return nl.join(lines), changed, skipped, samples
