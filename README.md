# SRT Fixer

Aplicație web (Docker, gândită pentru Unraid) care repară în bulk subtitrările `.srt` românești:

1. **Encoding:** corectează diacriticele stricate (`ambiþioºi`, `poliþie`, `minciunã` → `ambițioși`, `poliție`, `minciună`), adică Windows-1250 citit ca Windows-1252, și convertește sedila (ş, ţ) în virgulă (ș, ț). Salvează în UTF-8.
2. **Diacritice lipsă:** adaugă ă, â, î, ș, ț în subtitrări scrise fără diacritice sau cu diacritice parțiale, cu modelul [tiny-ro-diacritics](https://huggingface.co/Helios-Live/tiny-ro-diacritics).

*English: web UI + Docker image to bulk-fix Romanian .srt subtitles (mojibake/cedilla → UTF-8 with correct diacritics, and diacritics restoration for text written without them).*

## Funcții

- Interfață web cu selector de foldere (alegi doar `Movies/Batman` pentru teste, sau tot folderul).
- **Dry run** înainte de orice modificare; se păstrează `.bak` lângă fiecare fișier modificat.
- Monitorizare automată opțională: repară subtitrările noi `*.ro.srt` (doar encodingul).
- Adăugare de diacritice, doar manual: analiză rapidă (clasifică fișierele în fără / parțial / complet), previzualizare, aplicare.
- Fișierele parțiale: se modifică doar cuvintele care nu au deja diacritice. MAJUSCULELE și numele proprii (majusculă în mijlocul propoziției, plus o listă de excluderi) sunt tratate separat.

## Instalare pe Unraid

1. Descarcă `my-srt-fixer.xml` în `/boot/config/plugins/dockerMan/templates-user/`.
2. **Docker → Add Container →** alege template-ul **srt-fixer**, setează folderul de filme (se montează la `/media`) și **Apply**.
3. Deschide `http://IP-UNRAID:8766`.

Sau cu Docker direct:

```
docker run -d --name srt-fixer -p 8766:8766 \
  -v /mnt/user/Filme:/media -v /mnt/user/appdata/srt-fixer:/config \
  ghcr.io/foca68/srt-fixer:latest
```

(Înlocuiește `USER` cu contul GitHub care publică imaginea.) Pentru un disc din Unassigned Devices, montează `/mnt/disks/NUME` la `/media`.

## Folosire

- **Folder de lucru:** folosit de butoanele manuale (dry run, repară, diacritice). Se aplică recursiv.
- **Folder la monitorizare:** supravegheat automat dacă bifezi *Monitorizare automată*.
- **Diacritice:** rulează în ordinea *1. Analiză → 2. Previzualizare → 3. Aplică*. Pragurile de clasificare (implicit 1,5% și 20% cuvinte cu diacritice) se pot ajusta din card.
- Modelul (~11 MB) se descarcă din Hugging Face la prima folosire în `/config/model` și se încarcă în memorie doar cât durează jobul.

## Acuratețe

Pe 3 filme cu diacritice corecte (25.435 cuvinte, diacriticele scoase apoi restaurate), modelul a avut 99,01% acuratețe la nivel de cuvânt, circa 1.900 cuvinte/secundă pe CPU. Rămân greșeli, mai ales la forma articulată vs. nearticulată (plata/plată, vila/vilă) și la nume proprii. De aceea: dry run întâi, iar `.bak` rămâne lângă fiecare fișier.

`.bak` păstrează cea mai veche versiune a fișierului, deci revenirea la el anulează toate modificările.

## Securitate

Interfața nu are autentificare. Folosește-o doar în rețeaua locală, nu o expune pe internet.

## Dezvoltare

```
pip install flask
MEDIA_DIR=/calea/cu/subtitrari CONFIG_DIR=/tmp/cfg python app.py
```

`tools/test_diac.py` măsoară acuratețea modelului pe subtitrări deja corecte (necesită torch și modelul).

## Mulțumiri și licențe

Codul acestui proiect: MIT (vezi `LICENSE`). Modelul de diacritice este un proiect separat, **nu este inclus** în imagine, ci descărcat la prima rulare; consultă licența lui pe pagina Hugging Face.
