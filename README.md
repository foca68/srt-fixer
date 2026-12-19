# SRT Fixer

Aplicație web (Docker, gândită pentru Unraid) care repară în bulk subtitrările `.srt` românești:

1. **Encoding:** corectează diacriticele stricate (`ambiþioºi`, `poliþie`, `minciunã` → `ambițioși`, `poliție`, `minciună`), adică Windows-1250 citit ca Windows-1252, citește fișierele UTF-16 și convertește sedila (ş, ţ) în virgulă (ș, ț). Salvează în UTF-8.
2. **Diacritice lipsă:** adaugă ă, â, î, ș, ț în subtitrări scrise fără diacritice sau cu diacritice parțiale, cu modelul [tiny-ro-diacritics](https://huggingface.co/Helios-Live/tiny-ro-diacritics).
3. **Backup:** verifică, recuperează sau șterge fișierele `.bak` create la modificare.

*English: web UI + Docker image to bulk-fix Romanian .srt subtitles (mojibake, UTF-16 and cedilla to UTF-8 with correct diacritics, diacritics restoration for text written without them, backup recovery and cleanup).*

## Funcții

- Selector de foldere în interfață (alegi doar `Movies/Batman` pentru teste, sau tot folderul).
- Bară de progres și buton **Oprește** cu feedback („Se oprește după fișierul curent...", apoi „Oprit la 12/30").
- Tabel de rezultate cu filtru și buton de ștergere a rezultatelor.
- **Dry run** înainte de orice modificare; lângă fiecare fișier modificat se păstrează un `.bak` cu originalul.
- Monitorizare automată opțională: repară subtitrările noi `*.ro.srt` (doar encodingul).
- Adăugare de diacritice, doar manual: analiză rapidă (fără / parțial / complet), previzualizare, aplicare.
- Fișierele parțiale: se modifică doar cuvintele care nu au deja diacritice. MAJUSCULELE și numele proprii (majusculă în mijlocul propoziției, plus o listă de excluderi) sunt tratate separat.
- Fișierele care conțin caractere NUL (corupte) nu sunt niciodată scrise, ci sărite și raportate.

## Instalare pe Unraid

1. Descarcă `my-srt-fixer.xml` în `/boot/config/plugins/dockerMan/templates-user/`.
2. **Docker → Add Container →** alege template-ul **srt-fixer**, verifică folderul de filme (se montează la `/media`) și **Apply**.
3. Deschide `http://IP-UNRAID:8766`.

Sau cu Docker direct:

```
docker run -d --name srt-fixer -p 8766:8766 \
  -v /mnt/medialib:/media -v /mnt/user/appdata/srt-fixer:/config \
  ghcr.io/foca68/srt-fixer:latest
```

Pentru un disc din Unassigned Devices, montează `/mnt/disks/NUME` la `/media`.

## Folosire

- **Folder de lucru:** folosit de toate butoanele manuale, recursiv. Se păstrează între sesiuni.
- **1. Encoding:** *Dry run* listează ce s-ar repara, *Repară* scrie fișierele.
- **2. Diacritice:** *Analiză rapidă* → *Previzualizare* → *Aplică*. Pragurile de clasificare (implicit 1,5% și 20% cuvinte cu diacritice) și lista de cuvinte excluse se setează în *Opțiuni diacritice*.
- **3. Backup:** *Verifică .bak* arată starea fiecărui fișier; *Recuperează din .bak* restaurează originalul (opțional doar cele stricate sau lipsă); *Șterge .bak* elimină doar backup-urile unde subtitrarea curentă e validă (UTF-8, fără caractere NUL, fără nimic de reparat).
- **Monitorizare automată** (în *Setări*): repară subtitrările noi din folderul ales, la interval. Nu adaugă diacritice.
- Modelul (~11 MB) se descarcă din Hugging Face la prima folosire în `/config/model` și se încarcă în memorie doar cât durează jobul.
- Un singur job rulează la un moment dat.

## Acuratețe

Pe 3 filme cu diacritice corecte (25.435 cuvinte, diacriticele scoase apoi restaurate), modelul a avut 99,01% acuratețe la nivel de cuvânt, circa 1.900 cuvinte/secundă pe CPU. Rămân greșeli, mai ales la forma articulată vs. nearticulată (plata/plată, vila/vilă) și la nume proprii. De aceea: previzualizare întâi, iar `.bak` rămâne lângă fiecare fișier.

`.bak` păstrează cea mai veche versiune a fișierului, deci recuperarea anulează toate modificările.

## Securitate

Interfața poate modifica fișiere. Folosește-o doar în rețeaua locală. Opțional, setează variabilele `AUTH_USER` și `AUTH_PASS` pentru autentificare de bază (HTTP Basic).

## Dezvoltare

```
pip install flask
MEDIA_DIR=/calea/cu/subtitrari CONFIG_DIR=/tmp/cfg python app.py
```

`tools/test_diac.py` măsoară acuratețea modelului pe subtitrări deja corecte (necesită torch și modelul).

## Licențe

Codul acestui proiect: MIT (vezi `LICENSE`). Modelul de diacritice este un proiect separat, **nu este inclus** în imagine, ci descărcat la prima rulare; consultă licența lui pe pagina Hugging Face.
