"""Genera il sito: legge gli estratti, categorizza, cifra e prepara i file.

Uso:
    python build.py                 chiede la password
    python build.py --password xxx  password da riga di comando

Il file prodotto (sito/data.enc) e' cifrato con AES-256-GCM: su GitHub finisce
solo un blob illeggibile, che il browser decifra con la tua password.
"""
import argparse
import getpass
import gzip
import hashlib
import json
import os
import re
import sys
from datetime import datetime

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

from spese.pipeline import costruisci
from spese import risparmio as mod_risparmio
from spese import cedolini as mod_cedolini
from spese import config as mod_config
from spese import previdenza as mod_previdenza
from spese import cu as mod_cu

RADICE = os.path.dirname(os.path.abspath(__file__))
# tutte le sottocartelle vengono lette: gli Excel come estratti carta,
# i PDF come estratti del conto corrente
BASE_DATI = r"C:\Users\giuse\OneDrive\Documenti\07. Spese Personali"
FILE_OVERRIDE = os.path.join(RADICE, "data", "override.json")
FILE_REGOLE = os.path.join(RADICE, "data", "regole_personali.json")
# GitHub Pages pubblica solo dalla radice o da una cartella chiamata "docs":
# altri nomi non compaiono nemmeno fra le opzioni.
SITO = os.path.join(RADICE, "docs")

ITERAZIONI = 250_000  # PBKDF2: alto abbastanza da rendere lento un attacco


def cifra(dati: bytes, password: str) -> bytes:
    """salt(16) | iv(12) | ciphertext — formato letto dal browser via Web Crypto."""
    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=ITERAZIONI)
    chiave = kdf.derive(password.encode("utf-8"))
    testo_cifrato = AESGCM(chiave).encrypt(iv, dati, None)
    return salt + iv + testo_cifrato


def apre_i_dati_attuali(password: str) -> bool | None:
    """True se la password decifra il data.enc gia' pubblicato, False se no,
    None se non c'e' ancora un data.enc da confrontare."""
    percorso = os.path.join(SITO, "data.enc")
    if not os.path.exists(percorso):
        return None
    with open(percorso, "rb") as f:
        blob = f.read()
    if len(blob) < 64:
        return None
    salt, iv, testo_cifrato = blob[:16], blob[16:28], blob[28:]
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=ITERAZIONI)
    try:
        AESGCM(kdf.derive(password.encode("utf-8"))).decrypt(iv, testo_cifrato, None)
        return True
    except Exception:
        return False


def chiedi_password(messaggio: str) -> str:
    """Come getpass, ma su Windows mostra un * per ogni carattere.

    Con getpass non compare nulla mentre scrivi, e sembra che la finestra
    non accetti la tastiera.
    """
    try:
        import msvcrt
    except ImportError:
        return getpass.getpass(messaggio)
    print(messaggio, end="", flush=True)
    caratteri = []
    while True:
        c = msvcrt.getwch()
        if c in ("\r", "\n"):
            print()
            return "".join(caratteri)
        if c == "\x03":
            raise KeyboardInterrupt
        if c == "\b":
            if caratteri:
                caratteri.pop()
                print("\b \b", end="", flush=True)
        elif c in ("\x00", "\xe0"):
            msvcrt.getwch()  # tasti speciali (frecce, F1...): li ignoro
        else:
            caratteri.append(c)
            print("*", end="", flush=True)


def aggiorna_versione_sito() -> None:
    """Aggiunge ?v=<impronta> a CSS e JS in index.html.

    Senza questo il telefono continuerebbe a mostrare la versione in cache
    anche dopo un aggiornamento, e le correzioni sembrerebbero non applicate.
    """
    indice = os.path.join(SITO, "index.html")
    if not os.path.exists(indice):
        return

    impronta = hashlib.sha1()
    for nome in ("app.js", "style.css"):
        percorso = os.path.join(SITO, nome)
        if os.path.exists(percorso):
            with open(percorso, "rb") as f:
                impronta.update(f.read())
    versione = impronta.hexdigest()[:8]

    with open(indice, "r", encoding="utf-8") as f:
        html = f.read()
    nuovo = re.sub(r'(href="style\.css)(\?v=[a-f0-9]+)?"',
                   rf'\1?v={versione}"', html)
    nuovo = re.sub(r'(src="app\.js)(\?v=[a-f0-9]+)?"',
                   rf'\1?v={versione}"', nuovo)
    if nuovo != html:
        with open(indice, "w", encoding="utf-8") as f:
            f.write(nuovo)
        print(f"  versione sito       : {versione}")


def aggiungi_stipendio(dati: dict, base: str) -> None:
    """Pagina 'Stipendio' dai cedolini: nell'app (cifrata) e in chiaro sul PC.

    Un problema con i cedolini non deve impedire di aggiornare le spese.
    """
    try:
        analisi = mod_cedolini.analizza(base)
        if not analisi:
            print("  cedolini            : nessuno trovato")
            return
        prev_html = ""
        try:
            prev = mod_previdenza.analizza(base, analisi["righe"],
                                           mod_config.DATI.get("previdenza"))
            if prev:
                prev_html = mod_previdenza.sezione(prev)
                c = prev["controllo"]
                print(f"  previdenza          : {len(prev['vers'])} versamenti, "
                      f"{c['ok']} mesi tornano coi cedolini, {len(c['diversi'])} diversi")
            else:
                print("  previdenza          : nessun export Previp trovato")
        except Exception as ex:   # il fondo non deve fermare la pagina stipendio
            print(f"  previdenza          : ERRORE, sezione saltata ({ex})")
        cu_html = ""
        try:
            cu, cu_avvisi = mod_cu.leggi_tutte(base)
            analisi["avvisi"] += cu_avvisi
            if cu:
                cu_html = mod_cu.sezione(cu, analisi["righe"])
                print(f"  CU                  : {len(cu)} anni ({min(cu)}–{max(cu)})")
        except Exception as ex:   # le CU non devono fermare la pagina stipendio
            print(f"  CU                  : ERRORE, sezione saltata ({ex})")
        pagina = mod_cedolini.pagina(analisi, dati["generato_il"], prev_html, cu_html)
        dati["stipendio_html"] = pagina
        locale = mod_cedolini.scrivi_pagina_locale(pagina, base)
        print(f"  cedolini            : {len(analisi['righe'])} letti, "
              f"{len(analisi['mancanti'])} mesi mancanti, {len(analisi['avvisi'])} avvisi")
        if locale:
            print(f"      pagina sul PC   : {locale}")
    except Exception as ex:
        print(f"  cedolini            : ERRORE, pagina non aggiornata ({ex})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--password", help="password di cifratura del sito")
    ap.add_argument("--dati", default=BASE_DATI,
                    help="cartella che contiene gli estratti conto")
    args = ap.parse_args()

    password = args.password or chiedi_password("Password per proteggere i dati: ")
    if len(password) < 8:
        print("ERRORE: usa una password di almeno 8 caratteri.")
        return 1

    # Senza questo controllo un errore di battitura cifrava i dati con una
    # password che poi nessuno conosce, e l'app diceva "password errata".
    if apre_i_dati_attuali(password) is False:
        print("\nATTENZIONE: questa password NON apre i dati pubblicati adesso.")
        print("Se hai sbagliato a scriverla, chiudi la finestra e riprova.")
        if args.password:
            print("(password da riga di comando: proseguo comunque)")
        else:
            print("Se vuoi davvero usare questa password nuova, riscrivila.")
            if chiedi_password("Conferma la password: ") != password:
                print("Le due password non coincidono: non ho modificato nulla.")
                return 1

    print(f"Lettura degli estratti conto da:\n  {args.dati}\n")
    dati = costruisci(args.dati, FILE_OVERRIDE, FILE_REGOLE)
    dati["risparmio"] = mod_risparmio.analizza(dati["transazioni"],
                                               dati["statistiche"])
    dati["generato_il"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    aggiungi_stipendio(dati, args.dati)

    d = dati["diagnostica"]
    s = dati["statistiche"]
    print(f"  file letti          : {d['file_excel']} Excel, {d['file_pdf']} PDF")
    print(f"  movimenti letti     : {d['letti']}")
    fx = d.get("fineco_excel") or {}
    if fx.get("file"):
        print(f"  Fineco da Excel     : {fx['usati']} movimenti dal {fx['dal']} al {fx['al']} "
              f"(PDF fino al {fx['pdf_fino_al']}, {fx['gia_negli_estratti']} già negli estratti)")
    print(f"  duplicati scartati  : {d['duplicati_scartati']}")
    print(f"  movimenti unici     : {d['univoci']}")
    print(f"  da rivedere         : {d['da_rivedere']}")
    print(f"  viaggi rilevati     : {len(dati['viaggi'])}")
    print(f"  spese totali        : {s['totale_spese']:,.2f} EUR")
    print("  conti riconosciuti  :")
    for c in d["conti"]:
        print(f"      - {c}")

    grezzo = json.dumps(dati, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compresso = gzip.compress(grezzo, 9)
    cifrato = cifra(compresso, password)

    os.makedirs(SITO, exist_ok=True)
    percorso = os.path.join(SITO, "data.enc")
    with open(percorso, "wb") as f:
        f.write(cifrato)

    aggiorna_versione_sito()

    # copia di sicurezza dei dati in chiaro, solo sul PC (mai su GitHub)
    os.makedirs(os.path.join(RADICE, "data"), exist_ok=True)
    with open(os.path.join(RADICE, "data", "ultimo_export.json"), "wb") as f:
        f.write(grezzo)

    print(f"\nFatto. {len(grezzo)/1024:.0f} KB -> {len(cifrato)/1024:.0f} KB cifrati")
    print(f"  {percorso}")
    print("\nOra puoi pubblicare la cartella 'sito' su GitHub Pages.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
