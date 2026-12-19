"""Test tiny-ro-diacritics pe subtitrari care au deja diacritice corecte (UTF-8).
Scoate diacriticele din replici, ruleaza modelul si compara cu originalul.
Nu modifica niciun fisier. Utilizare: python test_diac.py fisier1.srt [fisier2.srt ...]
"""
import re, sys, time

STRIP = str.maketrans("ăâîșțşţĂÂÎȘȚŞŢ", "aaistst" "AAISTST")
SEDILA = str.maketrans("şţŞŢ", "șțȘȚ")
WORD = re.compile(r"[^\W\d_]+(?:['-][^\W\d_]+)*", re.UNICODE)


def read_text_lines(path):
    """Intoarce (toate liniile fisierului, indicii liniilor de replica)."""
    raw = open(path, "rb").read()
    text = raw.decode("utf-8-sig")
    lines = text.replace("\r\n", "\n").split("\n")
    idx = [i for i, l in enumerate(lines)
           if l.strip() and "-->" not in l and not l.strip().isdigit()]
    return lines, idx


def restore_lines(restorer, texts):
    """Incearca fisierul intreg (context), cu verificare ca liniile se pastreaza; altfel linie cu linie."""
    t0 = time.time()
    joined = "\n".join(texts)
    out = restorer(joined)
    if out.split("\n") == [None] or len(out.split("\n")) != len(texts):
        mode = "linie cu linie (modelul nu pastreaza structura pe fisier intreg)"
        out_lines = [restorer(t) if t.strip() else t for t in texts]
    else:
        mode = "fisier intreg (liniile pastrate)"
        out_lines = out.split("\n")
    return out_lines, mode, time.time() - t0


def run(path, restorer):
    lines, idx = read_text_lines(path)
    truth = [lines[i].translate(SEDILA) for i in idx]
    stripped = [t.translate(STRIP) for t in truth]
    n_diac = sum(1 for t in truth for c in t if c in "ăâîșțĂÂÎȘȚ")
    if n_diac < 20:
        print(f"  ATENTIE: fisierul are doar {n_diac} caractere cu diacritice; nu e bun ca adevar de referinta.")
    out, mode, secs = restore_lines(restorer, stripped)
    total = wrong = 0
    errors = []
    for a, b, s in zip(truth, out, stripped):
        wa, wb = WORD.findall(a), WORD.findall(b)
        if len(wa) != len(wb):
            total += len(wa); wrong += len(wa); errors.append((s, "(numar diferit de cuvinte)", a))
            continue
        for x, y in zip(wa, wb):
            total += 1
            if x != y:
                wrong += 1
                if len(errors) < 400:
                    errors.append((x.translate(STRIP), y, x))
    acc = 100 * (1 - wrong / max(total, 1))
    print(f"  Mod: {mode}")
    print(f"  Cuvinte: {total}, gresite: {wrong}, acuratete: {acc:.2f}%  |  timp: {secs:.1f}s ({total/max(secs,1e-9):.0f} cuvinte/s)")
    seen = set(); shown = 0
    for src, got, want in errors:
        if (got, want) in seen:
            continue
        seen.add((got, want)); shown += 1
        print(f"    {src:>14} -> model: {got:<14} corect: {want}")
        if shown >= 15:
            break
    return total, wrong


if __name__ == "__main__":
    from tiny_diacritics import Restorer
    t0 = time.time()
    fix = Restorer()
    print(f"Model incarcat in {time.time()-t0:.1f}s")
    T = W = 0
    for p in sys.argv[1:]:
        print(p)
        t, w = run(p, fix)
        T += t; W += w
    if len(sys.argv) > 2:
        print(f"TOTAL: {T} cuvinte, {W} gresite, {100*(1-W/max(T,1)):.2f}%")
