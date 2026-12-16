"""Certificazioni Uniche (CU / CUD) SACE: lettura e sezione della pagina Stipendio.

I PDF stanno in una sottocartella di "03. Cedolini SACE" (qualunque nome): si
riconoscono dal contenuto ("CERTIFICAZIONE LAVORO DIPENDENTE"), non dal nome.

Nel modello Zucchetti ogni importo sta subito a destra (e qualche punto più in
basso) del numero di casella: per ogni importo si cerca la casella più vicina
a sinistra sulla stessa riga. Le caselle con lo stesso numero in quadri
diversi (1, 4, 6...) si distinguono dalla pagina in cui stanno.
"""
import os
import re

import pdfplumber

from spese.cedolini import e, pct, trova_cartelle

IMPORTO = re.compile(r'^[\d.]+,\d\d$')
CASELLA = re.compile(r'^\d{1,3}$')

# (pagina riconosciuta da, casella) -> chiave
CAMPI = {
    ('fiscale', '1'): 'reddito', ('fiscale', '21'): 'irpef', ('fiscale', '22'): 'add_reg',
    ('fiscale', '26'): 'add_com_acconto', ('fiscale', '27'): 'add_com_saldo',
    ('fiscale', '29'): 'add_com_acconto_succ', ('fiscale', '121'): 'acc730_1',
    ('fiscale', '122'): 'acc730_2', ('fiscale', '126'): 'acc_cedolare_1', ('fiscale', '127'): 'acc_cedolare_2',
    ('previd', '412'): 'prev_dedotta', ('previd', '413'): 'prev_non_dedotta',
    ('previd', '441'): 'sanit_esente', ('previd', '442'): 'sanit_tassata',
    ('previd', '474'): 'benefit', ('previd', '475'): 'benefit_figli',
    ('inps', '4'): 'inps_imponibile', ('inps', '6'): 'inps_contributi',
}


def _num(s):
    return float(s.replace('.', '').replace(',', '.'))


def _tipo_pagina(testo):
    if 'DATI PREVIDENZIALI' in testo and 'INPS' in testo:
        return 'inps'
    if 'TFR maturato' in testo:
        return 'tfr'
    if 'PREVIDENZA' in testo and 'COMPLEMENTARE' in testo:
        return 'previd'
    if 'RITENUTE' in testo and 'REDDITI' in testo:
        return 'fiscale'
    return None


def leggi_cu(percorso):
    """Restituisce {'anno': ..., campi...} oppure None se il PDF non è una CU."""
    cu = {'file': os.path.basename(percorso)}
    with pdfplumber.open(percorso) as pdf:
        testo0 = pdf.pages[0].extract_text() or ''
        if 'CERTIFICAZIONE' not in testo0:
            return None
        for pagina in pdf.pages:
            testo = pagina.extract_text() or ''
            if 'CERTIFICAZIONE LAVORO DIPENDENTE' not in testo and 'Codice fiscale del percipiente' not in testo:
                continue
            m = re.search(r'Periodo di lavoro : dal \d\d/\d\d/(\d{4})', testo)
            if m:
                cu['anno'] = int(m.group(1))
            tipo = _tipo_pagina(testo)
            if not tipo:
                continue
            parole = pagina.extract_words()
            caselle = [w for w in parole if CASELLA.match(w['text'])]
            for w in parole:
                if not IMPORTO.match(w['text']):
                    continue
                vicine = [c for c in caselle if c['x0'] < w['x0'] and -1 <= w['top'] - c['top'] <= 9]
                if not vicine:
                    continue
                c = max(vicine, key=lambda c: c['x0'])
                k = CAMPI.get((tipo, c['text']))
                if k and k not in cu:
                    cu[k] = _num(w['text'])
    if 'anno' not in cu:
        # vecchi modelli: l'anno sta in "PERIODO D'IMPOSTA AAAA"
        with pdfplumber.open(percorso) as pdf:
            for pagina in pdf.pages:
                m = re.search(r"PERIODO D'IMPOSTA (\d{4})", pagina.extract_text() or '')
                if m:
                    cu['anno'] = int(m.group(1))
                    break
    return cu if 'anno' in cu and 'reddito' in cu else None


def leggi_tutte(base):
    """Tutte le CU nelle cartelle dei cedolini, una per anno."""
    per_anno, avvisi = {}, []
    for cartella in trova_cartelle(base):
        for radice, _, files in os.walk(cartella):
            for f in sorted(files):
                if not f.lower().endswith('.pdf'):
                    continue
                try:
                    cu = leggi_cu(os.path.join(radice, f))
                except Exception as ex:
                    avvisi.append(f'{f}: CU non leggibile ({ex})')
                    continue
                if cu:
                    per_anno.setdefault(cu['anno'], cu)
    return dict(sorted(per_anno.items())), avvisi


# =============================================================================
# CONFRONTO CON I CEDOLINI E SEZIONE HTML
# =============================================================================

def confronta(cu, righe):
    """Per ogni anno con CU e cedolini: reddito e IRPEF dai progressivi di dicembre."""
    esito = {}
    for anno, c in cu.items():
        dell_anno = [r for r in righe if r['anno'] == anno and r.get('prog')]
        if not dell_anno or not any(r['mese'] == 12 and r['tipo'] == 'mese' for r in dell_anno):
            continue
        ultimo = dell_anno[-1]['prog']
        esito[anno] = {'reddito': ultimo['irpef_imp'], 'irpef': ultimo['irpef'],
                       'inps': sum(r['t_inps'] for r in righe if r['anno'] == anno)}
    return esito


def _riga(lab, valori, cls=''):
    if cls != 'yr' and not any(valori):
        return ''   # riga senza dati in nessun anno
    return (f'<tr class="{cls}"><td class="l">{lab}</td>'
            + ''.join(f'<td class="n">{v}</td>' for v in valori) + '</tr>')


def _v(c, k):
    v = c.get(k, 0)
    return e(v) if v else ''


def sezione(cu, righe):
    if not cu:
        return ''
    anni = list(cu)
    conf = confronta(cu, righe)
    testa = '<tr><th>Dalla CU</th>' + ''.join(f'<th class="n">{a}</th>' for a in anni) + '</tr>'
    add = lambda c: c.get('add_reg', 0) + c.get('add_com_saldo', 0) + c.get('add_com_acconto', 0)
    corpo = [
        _riga('<b>Reddito di lavoro dipendente</b> (casella 1)', [_v(cu[a], 'reddito') for a in anni], 'tot'),
        _riga('IRPEF trattenuta (21)', [_v(cu[a], 'irpef') for a in anni], 'sub'),
        _riga('Aliquota media IRPEF', [pct(100 * cu[a].get('irpef', 0) / cu[a]['reddito']) for a in anni], 'sub'),
        _riga('Addizionali dell\'anno (22 + 26 + 27)', [e(add(cu[a])) for a in anni], 'sub'),
        _riga('— trattenute l\'anno dopo (22 + 27)', [e(cu[a].get('add_reg', 0) + cu[a].get('add_com_saldo', 0)) for a in anni], 'sub'),
        _riga('Imponibile INPS', [_v(cu[a], 'inps_imponibile') for a in anni]),
        _riga('Contributi INPS a tuo carico', [_v(cu[a], 'inps_contributi') for a in anni], 'sub'),
        _riga('Previdenza complementare dedotta (412)', [_v(cu[a], 'prev_dedotta') for a in anni]),
        _riga('— non dedotta, quindi tassata (413)', [_v(cu[a], 'prev_non_dedotta') for a in anni], 'sub'),
        _riga('Polizza sanitaria esente (441)', [_v(cu[a], 'sanit_esente') for a in anni]),
        _riga('— oltre il tetto, quindi tassata (442)', [_v(cu[a], 'sanit_tassata') for a in anni], 'sub'),
        _riga('Fringe benefit auto tassato (474–475)',
              [e(cu[a].get('benefit', 0) + cu[a].get('benefit_figli', 0)) if cu[a].get('benefit', 0) + cu[a].get('benefit_figli', 0) else '' for a in anni]),
        _riga('Acconti IRPEF da 730 trattenuti (121 + 122)',
              [e(cu[a].get('acc730_1', 0) + cu[a].get('acc730_2', 0)) if cu[a].get('acc730_1', 0) + cu[a].get('acc730_2', 0) else '' for a in anni]),
        _riga('Acconti cedolare secca da 730 trattenuti (126 + 127)',
              [e(cu[a].get('acc_cedolare_1', 0) + cu[a].get('acc_cedolare_2', 0)) if cu[a].get('acc_cedolare_1', 0) + cu[a].get('acc_cedolare_2', 0) else '' for a in anni]),
    ]
    # controllo con i cedolini
    controlli = []
    for a in anni:
        if a not in conf:
            controlli.append(('—', '—', '—'))
            continue
        d_red = cu[a]['reddito'] - conf[a]['reddito']
        d_irp = cu[a].get('irpef', 0) - conf[a]['irpef']
        d_inps = cu[a].get('inps_contributi', 0) - conf[a]['inps']
        fmt = lambda d: '<span class="pos">✓</span>' if abs(d) < 1 else f'<span class="neg">{"+" if d > 0 else "−"}{e(abs(d), 2)}</span>'
        controlli.append((fmt(d_red), fmt(d_irp), fmt(d_inps)))
    corpo.append(_riga('<b>Controllo con i cedolini</b>', ['' for _ in anni], 'yr'))
    corpo.append(_riga('Reddito = progressivo imponibile IRPEF di dicembre', [c[0] for c in controlli]))
    corpo.append(_riga('IRPEF = progressivo IRPEF pagata di dicembre', [c[1] for c in controlli]))
    corpo.append(_riga('INPS = somma dei cedolini', [c[2] for c in controlli]))

    # punti chiave
    pieni = [a for a in anni if cu[a].get('irpef')]
    note = []
    if len(pieni) >= 2:
        a0, a1 = pieni[0], pieni[-1]
        r0, r1 = cu[a0]['reddito'], cu[a1]['reddito']
        n0 = r0 - cu[a0]['irpef'] - add(cu[a0])
        n1 = r1 - cu[a1]['irpef'] - add(cu[a1])
        note.append(f"Dal {a0} al {a1} il reddito tassato passa da {e(r0)} a {e(r1)} € "
                    f"(<span class=\"pos\">+{pct(100 * (r1 / r0 - 1))}</span>), ma l'aliquota media IRPEF sale da "
                    f"{pct(100 * cu[a0]['irpef'] / r0)} a {pct(100 * cu[a1]['irpef'] / r1)}: tolte IRPEF e addizionali "
                    f"restano {e(n0)} → {e(n1)} € (+{pct(100 * (n1 / n0 - 1))}).")
    note.append("Il reddito della CU è già al netto dei contributi INPS e della previdenza dedotta, ma comprende la parte "
                "tassata di polizza sanitaria, previdenza oltre il tetto e auto: soldi che non vedi in busta.")
    note.append("Le addizionali regionale e comunale di un anno si pagano nei cedolini dell'anno dopo (da gennaio a novembre): "
                "per questo le addizionali dei cedolini 2026 corrispondono alla CU 2025.")
    ok = [a for a in anni if a in conf]
    if ok:
        note.append(f"Le CU {', '.join(map(str, ok))} sono state confrontate con i cedolini dello stesso anno: "
                    "✓ vuol dire che coincidono (entro 1 €).")
    return (f'<h2>Quadro fiscale dalle CU</h2><div class="card scroll"><table>{testa}{"".join(corpo)}</table>'
            + ''.join(f'<p class="note">{n}</p>' for n in note) + '</div>')
