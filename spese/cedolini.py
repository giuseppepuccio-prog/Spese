"""Analisi dei cedolini SACE (PDF Zucchetti).

Legge tutti i PDF nelle cartelle con "cedolin" nel nome, ricostruisce ogni
cedolino voce per voce e produce la pagina "Stipendio": la stessa pagina
finisce nell'app (cifrata dentro data.enc) e, in chiaro, nella cartella dei
cedolini come file HTML da aprire sul PC.

Le colonne del cedolino non si distinguono nel testo estratto, quindi si
usa la posizione orizzontale di ogni importo: a destra le competenze, al
centro le trattenute, tra parentesi i valori figurativi (benefit, TFR...).
Ogni cedolino viene verificato: la somma delle voci deve dare i totali
stampati, altrimenti finisce fra gli avvisi della pagina.
"""
import collections
import html
import os
import re
import statistics

import pdfplumber

MESI = ['Gennaio', 'Febbraio', 'Marzo', 'Aprile', 'Maggio', 'Giugno', 'Luglio',
        'Agosto', 'Settembre', 'Ottobre', 'Novembre', 'Dicembre']
ME = ['gen', 'feb', 'mar', 'apr', 'mag', 'giu', 'lug', 'ago', 'set', 'ott', 'nov', 'dic']
NOME_PAGINA = 'Analisi stipendio SACE.html'

# ---- gruppi di voci (codici Zucchetti) -------------------------------------
G_COMP = {
    '000014': 'fisso', 'Z00225': 'fisso', 'Z01301': 'fisso',
    # festività cadute di domenica: 1/22 del mensile per ciascuna, non è fisso
    'D51024': 'festivita',
    '003511': 'mensilita_agg', 'Z50000': 'mensilita_agg', 'Z50022': 'mensilita_agg',
    '000308': 'mbo', '000875': 'contributo_mutuo', 'F00880': 'rimborso_730',
    # premi variabili dell'epoca da quadro (2022): "BONUS 2021" e "Premio PAVAP"
    '003449': 'mbo', '002405': 'mbo',
    '002302': 'trasferte', '002303': 'trasferte', '002305': 'trasferte',
    '004912': 'rimborsi_spese', '000412': 'rimborsi_spese', '000430': 'rimborsi_spese',
    '004911': 'rimborsi_spese',   # rimborso spese asilo nido (welfare)
}
G_TRATT = {
    'Z00000': 'inps', 'Z00010': 'inps',
    'Z00093': 'inps',   # fondo di solidarieta' del settore assicurativo (da quadro), riscosso dall'INPS
    'F03020': 'irpef', 'F06020': 'irpef', 'F09100': 'irpef',
    'F09110': 'addizionali', 'F09130': 'addizionali', 'F09140': 'addizionali',
    'F00491': 'acconto_730', '002007': 'auto',
    # trattenute che in realta' correggono una competenza
    'Z00902': '-fisso', 'Z50023': '-mensilita_agg',
}
G_FIG = {'006844': 'tfr_fondo', '003501': 'polizza_sanitaria', '002252': 'ticket',
         '002253': 'ticket', '004556': 'polizza_extra', '002010': 'fringe_auto',
         # contributo SACE al fondo pensione: da dirigente (002842) e da quadro
         # (002844 + oneri di gestione 003845/003846)
         '002842': 'prev_azienda', '002844': 'prev_azienda',
         '003845': 'prev_azienda', '003846': 'prev_azienda'}

# Inflazione media annua ISTAT (NIC). Aggiungi qui gli anni nuovi quando escono.
INFLAZIONE = {2022: 8.1, 2023: 5.7, 2024: 1.0, 2025: 1.5}

# Limiti fiscali usati nei testi (art. 51 e art. 10 TUIR)
ESENZIONE_SANITARIA = 3615.20
DEDUCIBILITA_PREVIDENZA = 5164.57

# Scaglioni IRPEF (limite superiore, aliquota). SACE applica a ogni cedolino,
# 13ª e 14ª comprese, gli scaglioni annui divisi per 14; a dicembre il
# conguaglio ricalcola tutto sull'anno. Aggiungi qui gli anni nuovi.
SCAGLIONI = {
    2022: [(15000, .23), (28000, .25), (50000, .35), (None, .43)],
    2023: [(15000, .23), (28000, .25), (50000, .35), (None, .43)],
    2024: [(28000, .23), (50000, .35), (None, .43)],
    2025: [(28000, .23), (50000, .35), (None, .43)],
    2026: [(28000, .23), (50000, .33), (None, .43)],
}


def irpef_periodo(imponibile, anno, periodi=14):
    """IRPEF di un cedolino con gli scaglioni annui divisi per 'periodi'."""
    sc = SCAGLIONI.get(anno) or SCAGLIONI[max(SCAGLIONI)]
    t, lo = 0.0, 0.0
    for hi, aliq in sc:
        hi = float('inf') if hi is None else hi / periodi
        if imponibile > lo:
            t += (min(imponibile, hi) - lo) * aliq
        lo = hi
    return round(t, 2)

NUM = re.compile(r'^\(?-?[\d.]+,\d{2,5}\)?(GG|hm|%)?$')
CODICE = re.compile(r'^[A-Z0-9]{6}')


def _num(s):
    s = s.strip('()€').replace('GG', '').replace('hm', '').replace('%', '')
    return float(s.replace('.', '').replace(',', '.'))


def e(x, dec=0):
    """Numero all'italiana: 1.234,5"""
    return f"{x:,.{dec}f}".replace(',', 'X').replace('.', ',').replace('X', '.')


def pct(x):
    return f"{x:.1f}%".replace('.', ',')


# =============================================================================
# 1. LETTURA DEI PDF
# =============================================================================

def trova_cartelle(base):
    if not os.path.isdir(base):
        return []
    return [os.path.join(base, d) for d in sorted(os.listdir(base))
            if 'cedolin' in d.lower() and os.path.isdir(os.path.join(base, d))]


def _righe_voci(pagina):
    """Raggruppa le parole per riga e ricompone il testo 'spaziato'.

    Alcune voci sono stampate con le lettere distanziate ("1.1 2 2 , 8 3"):
    pdfplumber le restituisce come tanti frammenti, che qui si riuniscono.
    """
    parole = [w for w in pagina.extract_words()
              if w['x0'] > 28 and 280 < w['top'] < 690]
    righe = {}
    for w in parole:
        righe.setdefault(round(w['top'] / 3), []).append(w)
    for k in sorted(righe):
        unite = []
        for w in sorted(righe[k], key=lambda w: w['x0']):
            w = dict(w)
            if (unite and len(w['text']) <= 3
                    and unite[-1].get('sp', len(unite[-1]['text']) <= 3)
                    and w['x0'] - unite[-1]['x1'] < 8):
                unite[-1]['text'] += w['text']
                unite[-1]['x1'] = w['x1']
                unite[-1]['sp'] = True
            else:
                unite.append(w)
        for w in unite:
            w['text'] = w['text'].lstrip('*')
        yield unite


def leggi_cedolino(percorso):
    c = {'file': percorso, 'voci': []}
    with pdfplumber.open(percorso) as pdf:
        for pagina in pdf.pages:
            testo = pagina.extract_text() or ''
            if 'CERTIFICAZIONE LAVORO DIPENDENTE' in testo:
                c['cu'] = True   # è una CU: la legge spese/cu.py
                return c
            if 'VOCI VARIABILI' not in testo:
                continue   # foglio presenze
            m = re.search(r'DISTACCO : (\w+) (\d{4})', testo)
            if m and m.group(1) in MESI:
                c['mese'], c['anno'] = MESI.index(m.group(1)) + 1, int(m.group(2))
            m = re.search(r'\n([\d.]+,\d{5}) ([\d.]+,\d{5})\n', testo)
            if m:
                c['paga_base'], c['ad_pers'] = _num(m.group(1)), _num(m.group(2))
            else:
                # layout da quadro (fino a giu 2022): tre elementi della retribuzione
                # sulla stessa riga, senza ad personam
                m = re.search(r'\n([\d.]+,\d{5}) ([\d.]+,\d{5}) ([\d.]+,\d{5})\n', testo)
                if m:
                    c['paga_base'], c['ad_pers'] = sum(map(_num, m.groups())), 0.0
            m = re.search(r'^(Dirigente|Quadro[^\n]*)', testo, re.M)
            if m:
                c['qualifica'] = 'Dirigente' if m.group(1).startswith('Dirigente') else m.group(1).strip()
            for k, rx in [('tot_comp', r'TOTALE COMPETENZE ([\d.,]+)'),
                          ('tot_tratt', r'TOTALE TRATTENUTE ([\d.,]+)'),
                          ('netto', r'(-?[\d.]+,\d\d)€')]:
                m = re.search(rx, testo)
                if m:
                    c[k] = _num(m.group(1))
            m = re.search(r'Imp\. INPS Imp\. INAIL Imp\. IRPEF IRPEF pagata\n'
                          r'([\d.,]+) ([\d.,]+) ([\d.,]+) ([\d.,]+)', testo)
            if m:
                c['prog'] = dict(zip(['inps', 'inail', 'irpef_imp', 'irpef'],
                                     map(_num, m.groups())))
            for parole in _righe_voci(pagina):
                testi = [w['text'] for w in parole]
                i = next((i for i, t in enumerate(testi) if CODICE.match(t)
                          and any(ch.isdigit() for ch in t[:6])), None)
                if i is None:
                    continue
                v = {'code': testi[i][:6], 'comp': None, 'tratt': None,
                     'fig': None, 'base': None}
                desc = [testi[i][6:]] if len(testi[i]) > 6 else []
                for w in parole[i + 1:]:
                    t = w['text']
                    if NUM.match(t):
                        val = _num(t)
                        if t.endswith(')'):
                            v['fig'] = val
                        elif w['x1'] > 505:
                            v['comp'] = val
                        elif w['x1'] > 440:
                            v['tratt'] = val
                        elif not t.endswith(('GG', 'hm', '%')):
                            v['base'] = val
                    elif t not in ('(', '*'):
                        desc.append(t)
                v['desc'] = ' '.join(desc).strip()
                c['voci'].append(v)
    return c


def _riassumi(c):
    """Da elenco voci a una riga con i gruppi sommati."""
    codici = {v['code'] for v in c['voci']}
    tipo = ('14ma' if '003511' in codici and '000014' not in codici else
            '13ma' if 'Z50000' in codici and '000014' not in codici else 'mese')
    r = collections.defaultdict(float)
    r.update(anno=c['anno'], mese=c['mese'], tipo=tipo, netto=c.get('netto', 0),
             lordo=c.get('tot_comp', 0), tratt=c.get('tot_tratt', 0),
             paga_base=c.get('paga_base', 0), ad_pers=c.get('ad_pers', 0),
             qualifica=c.get('qualifica', ''),
             prog=c.get('prog'), file=os.path.basename(c['file']))
    for v in c['voci']:
        k = v['code']
        if v['comp']:
            r['c_' + G_COMP.get(k, 'altro')] += v['comp']
        if v['tratt']:
            g = G_TRATT.get(k, 'altro')
            if g.startswith('-'):
                r['c_' + g[1:]] -= v['tratt']
            else:
                r['t_' + g] += v['tratt']
        if v['fig'] and k in G_FIG:
            r['f_' + G_FIG[k]] += v['fig']
        if G_COMP.get(k) == 'mbo' and v['comp']:
            r['mbo_desc'] = v['desc']
        if k == '006990':
            r['prev_progr'] = v['fig'] or 0
        base = v['base'] or 0
        if k == 'F02000': r['imp_irpef'] += base
        if k == 'F06000': r['imp_irpef_aut'] += base
        if k == 'Z00000': r['imp_inps'] += base
        if k == 'F01998': r['prev_deducibile'] += base
        if k == 'F01999': r['sanit_tassata'] += base
        if k == 'ZP0225': r['fringe_tass'] += v['fig'] or 0
    r['netto_pulito'] = (r['netto'] - r['c_trasferte'] - r['c_rimborsi_spese']
                         - r['c_rimborso_730'] + r['t_acconto_730'])
    somma_c = sum(v['comp'] or 0 for v in c['voci'])
    somma_t = sum(v['tratt'] or 0 for v in c['voci'])
    r['quadra'] = abs(somma_c - r['lordo']) < 0.02 and abs(somma_t - r['tratt']) < 0.02
    r['lbl'] = f"{ME[r['mese'] - 1]} {str(r['anno'])[2:]}" + ('' if tipo == 'mese' else ' ' + tipo)
    return r


def _ordine(r):
    # la 14ª precede giugno e la 13ª precede dicembre: lo confermano i progressivi
    return (r['anno'], r['mese'], 0 if r['tipo'] != 'mese' else 1)


def leggi_tutti(base):
    righe, avvisi, n_file = {}, [], 0
    for cartella in trova_cartelle(base):
        for radice, _, files in os.walk(cartella):
            for f in sorted(files):
                if not f.lower().endswith('.pdf'):
                    continue
                n_file += 1
                percorso = os.path.join(radice, f)
                try:
                    c = leggi_cedolino(percorso)
                    if c.get('cu'):
                        n_file -= 1
                        continue
                    if 'anno' not in c or not c['voci']:
                        avvisi.append(f'{f}: non sembra un cedolino, ignorato')
                        continue
                    r = _riassumi(c)
                except Exception as ex:   # un PDF rovinato non deve fermare tutto
                    avvisi.append(f'{f}: non leggibile ({ex})')
                    continue
                chiave = (r['anno'], r['mese'], r['tipo'])
                if chiave in righe:
                    if abs(righe[chiave]['netto'] - r['netto']) > 0.01:
                        avvisi.append(f"{r['lbl']}: due cedolini diversi per lo stesso mese "
                                      f"({righe[chiave]['file']} e {f}), tengo il primo")
                    continue   # stesso cedolino caricato due volte
                if not r['quadra']:
                    avvisi.append(f"{r['lbl']}: la somma delle voci non coincide con i totali, "
                                  "controlla il cedolino")
                righe[chiave] = r
    return sorted(righe.values(), key=_ordine), avvisi, n_file


# =============================================================================
# 2. ANALISI
# =============================================================================

def _mancanti(righe):
    """Mesi assenti fra il primo e l'ultimo cedolino, con stima dai progressivi."""
    presenti = {(r['anno'], r['mese'], r['tipo']) for r in righe}
    if not righe:
        return []
    primo, ultimo = righe[0], righe[-1]
    attesi = []
    for anno in range(primo['anno'], ultimo['anno'] + 1):
        for mese in range(1, 13):
            for tipo in (['14ma'] if mese == 6 else []) + (['13ma'] if mese == 12 else []) + ['mese']:
                k = (anno, mese, 0 if tipo != 'mese' else 1)
                if _ordine(primo) <= k <= _ordine(ultimo) and (anno, mese, tipo) not in presenti:
                    attesi.append((anno, mese, tipo))
    # stima: i progressivi del cedolino successivo includono i mesi mancanti
    per_anno = collections.defaultdict(list)
    for r in righe:
        per_anno[r['anno']].append(r)
    risultati = []
    buchi = collections.OrderedDict()
    for anno, mese, tipo in attesi:
        dopo = next((r for r in per_anno[anno] if _ordine(r) > (anno, mese, 0 if tipo != 'mese' else 1)), None)
        buchi.setdefault((anno, id(dopo) if dopo else None), []).append((anno, mese, tipo, dopo))
    for (anno, _), gruppo in buchi.items():
        dopo = gruppo[0][3]
        prima = None
        for r in per_anno[anno]:
            if _ordine(r) < (gruppo[0][0], gruppo[0][1], 0 if gruppo[0][2] != 'mese' else 1):
                prima = r
        stima = None
        if dopo and dopo.get('prog') and (prima is None or prima.get('prog')):
            p0 = prima['prog'] if prima else {'inps': 0, 'irpef': 0}
            stima = {'inps': dopo['prog']['inps'] - dopo['imp_inps'] - p0['inps'],
                     'irpef': dopo['prog']['irpef'] - dopo['t_irpef'] - p0['irpef']}
        nomi = [f"{ME[m - 1]} {str(a)[2:]}" + ('' if t == 'mese' else ' ' + t) for a, m, t, _ in gruppo]
        risultati.append({'anno': anno, 'mese': gruppo[0][1], 'tipo': gruppo[0][2],
                          'nomi': nomi, 'stima': stima, 'dopo': dopo})
    return risultati


def analizza(base):
    righe, avvisi, n_file = leggi_tutti(base)
    if not righe:
        return None
    Y = collections.OrderedDict()
    for r in righe:
        y = Y.setdefault(r['anno'], collections.defaultdict(float))
        for k, v in r.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in (
                    'anno', 'mese', 'paga_base', 'ad_pers', 'prev_progr'):
                y[k] += v
        y['n'] += 1
    # il progressivo 006990 si ferma al mese precedente: meglio sommare le voci
    for y in Y.values():
        y['prev_azienda'] = y['f_prev_azienda']
    mensili = [r for r in righe if r['tipo'] == 'mese']
    ordinari = [r for r in mensili if not r.get('c_mbo')]
    ord_media = {a: statistics.mean([r['netto_pulito'] for r in ordinari if r['anno'] == a] or [0]) for a in Y}

    # periodi di retribuzione fissa: cambiano quando cambia paga base o ad personam
    periodi = []
    for r in mensili:
        chiave = (r['paga_base'], r['ad_pers'])
        if not periodi or periodi[-1]['chiave'] != chiave:
            periodi.append({'chiave': chiave, 'da': r, 'a': r, 'qualifica': r['qualifica']})
        periodi[-1]['a'] = r

    mancanti = _mancanti(righe)
    # un mese mancante con imponibile molto sopra il normale contiene quasi
    # certamente un premio: lo stimo togliendo un mese ordinario
    fisso_tipico = statistics.median([r['imp_inps'] for r in ordinari if r['imp_inps']] or [0])
    for m in mancanti:
        s = m['stima']
        if s and len(m['nomi']) == 1 and s['inps'] > 2 * fisso_tipico:
            m['mbo_stimato'] = s['inps'] - fisso_tipico

    mbo = [{'quando': r['lbl'], 'anno': r['anno'], 'desc': r.get('mbo_desc') or 'MBO',
            'importo': r['c_mbo'], 'netto': r['netto_pulito'] - ord_media[r['anno']], 'stimato': False}
           for r in mensili if r.get('c_mbo')]
    for m in mancanti:
        if m.get('mbo_stimato'):
            mbo.append({'quando': m['nomi'][0] + ' (mancante)', 'anno': m['anno'],
                        'desc': f"MBO {m['anno'] - 1} (stima)", 'importo': m['mbo_stimato'],
                        'netto': None, 'stimato': True})
    mbo.sort(key=lambda x: x['anno'])

    return {'righe': righe, 'anni': Y, 'ord_media': ord_media, 'periodi': periodi,
            'mancanti': mancanti, 'mbo': mbo, 'avvisi': avvisi, 'n_file': n_file}


# =============================================================================
# 3. PAGINA
# =============================================================================

def _aliq(y):
    imp = y['imp_irpef'] + y['imp_irpef_aut']
    return 100 * y['t_irpef'] / imp if imp else 0


def _grafico_cedolini(righe):
    W, H, L, B, T = 1100, 330, 52, 52, 16
    bw = (W - L - 10) / len(righe)
    mx = max(max(r['netto'] for r in righe), max(r['paga_base'] + r['ad_pers'] for r in righe))
    mx = int(mx / 4000 + 1) * 4000
    y = lambda v: T + (H - T - B) * (1 - min(v, mx) / mx)
    g = []
    for t in range(0, mx + 1, 4000):
        g.append(f'<line x1="{L}" x2="{W-10}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+4:.1f}" class="ax" text-anchor="end">{e(t/1000)}k</text>')
    for i, r in enumerate(righe):
        x = L + i * bw
        base = r['netto_pulito']
        extra = r['netto'] - base
        cls = 'b-mbo' if r.get('c_mbo') else 'b-agg' if r['tipo'] != 'mese' else 'b-ord'
        tip = html.escape(f"{r['lbl']}: netto {e(r['netto'])} € (rimborsi/730 {e(extra)} €), lordo {e(r['lordo'])} €")
        g.append(f'<rect x="{x+1:.1f}" y="{y(base):.1f}" width="{bw-2:.1f}" height="{max(y(0)-y(base),0):.1f}" class="{cls}"><title>{tip}</title></rect>')
        if extra > 1:
            g.append(f'<rect x="{x+1:.1f}" y="{y(base+extra):.1f}" width="{bw-2:.1f}" height="{y(base)-y(base+extra):.1f}" class="b-rimb"><title>{tip}</title></rect>')
        if r['mese'] == 1 and r['tipo'] == 'mese' or i == 0:
            g.append(f'<text x="{x+2:.1f}" y="{H-B+32}" class="ax">{r["anno"]}</text>'
                     f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{T}" y2="{H-B+20}" class="sep"/>')
        if r['tipo'] == 'mese':
            g.append(f'<text x="{x+bw/2:.1f}" y="{H-B+14}" class="ax sm" text-anchor="middle">{ME[r["mese"]-1][0]}</text>')
    punti = ' '.join(f"{L+i*bw+bw/2:.1f},{y(r['paga_base']+r['ad_pers']):.1f}"
                     for i, r in enumerate(righe) if r['tipo'] == 'mese')
    g.append(f'<polyline points="{punti}" class="ln"/>')
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Netto per cedolino">{"".join(g)}</svg>'


def _grafico_stagionale(righe, anni):
    W, H, L, B, T = 1100, 300, 52, 30, 14
    serie = []
    for a in anni:
        p = [(r['mese'], r['netto_pulito']) for r in righe if r['anno'] == a
             and r['tipo'] == 'mese' and not r.get('c_mbo') and r['mese'] < 12]
        if p:
            serie.append((a, p))
    valori = [v for _, p in serie for _, v in p]
    lo, hi = int(min(valori) / 200) * 200 - 200, int(max(valori) / 200) * 200 + 400
    x = lambda m: L + (m - 1) * (W - L - 60) / 11
    y = lambda v: T + (H - T - B) * (1 - (v - lo) / (hi - lo))
    g = []
    passo = 200 if hi - lo <= 2000 else 500
    for t in range(lo, hi + 1, passo):
        g.append(f'<line x1="{L}" x2="{W-20}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+4:.1f}" class="ax" text-anchor="end">{e(t)}</text>')
    for m in range(1, 13):
        g.append(f'<text x="{x(m):.1f}" y="{H-8}" class="ax" text-anchor="middle">{ME[m-1]}</text>')
    for i, (a, p) in enumerate(serie[-4:]):   # al massimo 4 anni, gli ultimi
        g.append(f'<polyline points="{" ".join(f"{x(m):.1f},{y(v):.1f}" for m, v in p)}" class="s s{i}"/>')
        for m, v in p:
            g.append(f'<circle cx="{x(m):.1f}" cy="{y(v):.1f}" r="3.5" class="d{i}"><title>{ME[m-1]} {a}: {e(v)} €</title></circle>')
        lm, lv = p[-1]
        g.append(f'<text x="{x(lm)+8:.1f}" y="{y(lv)+4:.1f}" class="lab d{i}">{a}</text>')
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Netto ordinario per mese">{"".join(g)}</svg>'


def _tr(celle, cls=''):
    return f'<tr class="{cls}">' + ''.join(celle) + '</tr>'


def _td(v, cls='n'):
    return f'<td class="{cls}">{v}</td>'


def _cifra(v):
    return '' if abs(v) < 0.5 else e(v)


VOCI_ANNO = [
    ('Fisso (paga base + ad personam)', 'c_fisso', ''),
    ('Festività cadute di domenica', 'c_festivita', ''), ('13ª e 14ª', 'c_mensilita_agg', ''),
    ('MBO (premio anno prec.)', 'c_mbo', ''), ('Contributo interessi mutuo', 'c_contributo_mutuo', ''),
    ('Trasferte (rimborsi)', 'c_trasferte', ''), ('Altri rimborsi spese', 'c_rimborsi_spese', ''),
    ('Rimborso 730', 'c_rimborso_730', ''), ('Altre competenze', 'c_altro', ''),
    ('<b>Totale competenze</b>', 'lordo', 'tot'),
    ('INPS', 't_inps', 'sub'), ('IRPEF', 't_irpef', 'sub'), ('Addizionali reg./com.', 't_addizionali', 'sub'),
    ('Acconto 730', 't_acconto_730', 'sub'), ('Quota auto a tuo carico', 't_auto', 'sub'),
    ('Altre trattenute', 't_altro', 'sub'),
    ('<b>Totale trattenute</b>', 'tratt', 'tot'), ('<b>NETTO</b>', 'netto', 'tot net'),
]
COLONNE_MESE = [('Fisso', 'c_fisso'), ('Fest. dom.', 'c_festivita'), ('13/14ª', 'c_mensilita_agg'), ('MBO', 'c_mbo'),
                ('Mutuo', 'c_contributo_mutuo'), ('Rimb./730', None), ('INPS', 't_inps'),
                ('IRPEF', 't_irpef'), ('Addiz.', 't_addizionali'), ('Auto', 't_auto'),
                ('Netto', 'netto'), ('Netto ord.', 'netto_pulito'), ('Imp. IRPEF', 'imp_irpef'),
                ('Polizza tassata', 'sanit_tassata'), ('Prev. dedotta', 'prev_deducibile')]


def _tabella_anni(a):
    Y, anni = a['anni'], list(a['anni'])
    ultimo = a['righe'][-1]
    parziale = lambda y: '*' if Y[y]['n'] < 14 else ''
    testa = '<tr><th>Voce</th>' + ''.join(f'<th class="n">{y}{parziale(y)}</th>' for y in anni) + '</tr>'
    corpo = []
    for lab, k, cls in VOCI_ANNO:
        if all(abs(Y[y][k]) < 0.5 for y in anni):
            continue
        corpo.append(_tr([_td(lab, 'l')] + [_td(_cifra(Y[y][k])) for y in anni], cls))
    corpo.append(_tr([_td('Netto medio mese ordinario (senza MBO, rimborsi, 730)', 'l')]
                     + [_td(e(a['ord_media'][y])) for y in anni], 'hl'))
    corpo.append(_tr([_td('Aliquota IRPEF media effettiva', 'l')] + [_td(pct(_aliq(Y[y]))) for y in anni]))
    corpo.append(_tr([_td('Inflazione ISTAT (NIC)', 'l')]
                     + [_td(pct(INFLAZIONE[y]) if y in INFLAZIONE else '—') for y in anni]))
    return f'<table>{testa}{"".join(corpo)}</table>'


def _tabella_benefit(a):
    Y, anni = a['anni'], list(a['anni'])
    testa = '<tr><th>Benefit (fuori busta)</th>' + ''.join(f'<th class="n">{y}</th>' for y in anni) + '</tr>'
    voci = [('Previdenza complementare a carico SACE', 'prev_azienda', ''),
            ('TFR versato al fondo', 'f_tfr_fondo', ''),
            ('Polizza sanitaria pagata da SACE', 'f_polizza_sanitaria', ''),
            ('Buoni pasto', 'f_ticket', ''),
            ('— di cui polizza tassata come reddito', 'sanit_tassata', 'sub'),
            ('— fringe benefit auto tassato', 'fringe_tass', 'sub')]
    corpo = [_tr([_td(lab, 'l')] + [_td(_cifra(Y[y][k])) for y in anni], cls) for lab, k, cls in voci]
    return f'<table>{testa}{"".join(corpo)}</table>'


def _tabella_mesi(a):
    testa = '<tr><th>Cedolino</th>' + ''.join(f'<th class="n">{c}</th>' for c, _ in COLONNE_MESE) + '</tr>'
    mancanti_dopo = collections.defaultdict(list)
    for m in a['mancanti']:
        mancanti_dopo[id(m['dopo'])].append(m)
    corpo, prec = [], None
    for r in a['righe']:
        if r['anno'] != prec:
            corpo.append(f'<tr class="yr"><td colspan="{len(COLONNE_MESE)+1}">{r["anno"]}</td></tr>')
        prec = r['anno']
        for m in mancanti_dopo.get(id(r), []):
            corpo.append(f'<tr class="miss"><td class="l">{", ".join(m["nomi"])}</td>'
                         f'<td colspan="{len(COLONNE_MESE)}">{_nota_mancante(m)}</td></tr>')
        celle = [_td(r['lbl'], 'l')]
        for _, k in COLONNE_MESE:
            if k is None:
                v = r['c_trasferte'] + r['c_rimborsi_spese'] + r['c_rimborso_730'] - r['t_acconto_730']
            else:
                v = r.get(k, 0)
            if k == 'netto_pulito' and (r['tipo'] != 'mese' or r.get('c_mbo')):
                v = 0
            celle.append(_td(_cifra(v), 'n b' if k == 'netto' else 'n'))
        corpo.append(_tr(celle, 'mbo' if r.get('c_mbo') else 'agg' if r['tipo'] != 'mese' else ''))
    return f'<div class="scroll"><table class="m">{testa}{"".join(corpo)}</table></div>'


def _controllo_mensilita(a):
    """Verifica di 13ª e 14ª: importo, INPS, IRPEF ricalcolata, TFR."""
    righe = a['righe']
    agg = [r for r in righe if r['tipo'] != 'mese']
    if not agg:
        return ''
    testa = ('<tr><th>Cedolino</th><th class="n">Lordo</th><th class="n">Mensile in vigore</th><th class="n">INPS</th>'
             '<th class="n">IRPEF trattenuta</th><th class="n">IRPEF ricalcolata</th><th class="n">TFR al fondo</th>'
             '<th class="n">Netto</th><th>Esito</th></tr>')
    corpo, esiti = [], {}
    for r in agg:
        attesa = irpef_periodo(r['imp_irpef_aut'], r['anno']) + irpef_periodo(r['imp_irpef'], r['anno'])
        mensile = r['paga_base'] + r['ad_pers']
        ok_lordo = abs(r['c_mensilita_agg'] - mensile) < 1
        ok_irpef = abs(r['t_irpef'] - attesa) < 1 if r['anno'] in SCAGLIONI else None
        # TFR = retribuzione / 13,5 meno lo 0,50% dell'imponibile INPS (se c'è ancora contribuzione)
        tfr_atteso = r['lordo'] / 13.5 - (0.005 * r['imp_inps'] if r['t_inps'] > 1 else 0)
        ok_tfr = abs(r['f_tfr_fondo'] - tfr_atteso) < 1
        problemi = [t for t, ok in (('importo', ok_lordo), ('IRPEF', ok_irpef), ('TFR', ok_tfr), ('totali', r['quadra']))
                    if ok is False]
        esiti[id(r)] = (ok_lordo, ok_irpef, ok_tfr, problemi)
        esito = ('<span class="pos">✓ corretto</span>' if not problemi else
                 f'<span class="neg">da verificare: {", ".join(problemi)}</span>')
        corpo.append(f'<tr><td class="l">{r["lbl"]}</td><td class="n">{e(r["lordo"], 2)}</td><td class="n">{e(mensile, 2)}</td>'
                     f'<td class="n">{e(r["t_inps"], 2)}</td><td class="n">{e(r["t_irpef"], 2)}</td><td class="n">{e(attesa, 2)}</td>'
                     f'<td class="n">{e(r["f_tfr_fondo"], 2)}</td><td class="n">{e(r["netto"], 2)}</td><td class="l">{esito}</td></tr>')

    # commento sull'ultima 13ª o 14ª
    u = agg[-1]
    ok_lordo, ok_irpef, ok_tfr, problemi = esiti[id(u)]
    nome = '13ª' if u['tipo'] == '13ma' else '14ª'
    prec = next((r for r in reversed(agg[:-1]) if r['tipo'] == u['tipo']), None)
    p = [f"<b>{nome} di {u['lbl'].split(' ')[0]} {u['anno']}: "
         + ('tutto torna.' if not problemi else f"qualcosa non torna ({', '.join(problemi)}).") + "</b>"]
    p.append(f"Lordo {e(u['lordo'], 2)} € = una mensilità piena di {e(u['paga_base'] + u['ad_pers'], 2)} € "
             f"(paga base {e(u['paga_base'], 2)} + ad personam {e(u['ad_pers'], 2)})"
             + (", già con l'ultimo aumento" if a['periodi'] and a['periodi'][-1]['da']['anno'] == u['anno'] else '') + ".")
    if u['t_inps'] < 1:
        p.append("Niente INPS: il massimale contributivo dell'anno era già stato superato.")
    else:
        p.append(f"INPS {e(u['t_inps'], 2)} €.")
    t_aut = irpef_periodo(u['imp_irpef_aut'], u['anno'])
    t_ord = irpef_periodo(u['imp_irpef'], u['anno'])
    testo_irpef = (f"IRPEF {e(u['t_irpef'], 2)} €: {e(t_aut, 2)} € sulla {nome}, calcolati con gli scaglioni annui divisi per 14 "
                   "come per ogni cedolino")
    if u['imp_irpef'] > 0:
        testo_irpef += (f", più {e(t_ord, 2)} € sui {e(u['imp_irpef'], 2)} € di contributo SACE al fondo pensione oltre il tetto "
                        "deducibile, che diventano reddito")
    p.append(testo_irpef + (' — ricalcolata al centesimo.' if ok_irpef else '.'))
    if u['imp_irpef'] > 0 and u['mese'] == 12:
        sotto = round(u['imp_irpef'] * (.43 - SCAGLIONI.get(u['anno'], SCAGLIONI[max(SCAGLIONI)])[0][1]))
        dic_prec = next((r for r in righe if r['anno'] == u['anno'] - 1 and r['mese'] == 12 and r['tipo'] == 'mese'), None)
        extra = ''
        if dic_prec:
            cong = dic_prec['t_irpef'] - irpef_periodo(dic_prec['imp_irpef'], dic_prec['anno']) \
                   - irpef_periodo(dic_prec['imp_irpef_aut'], dic_prec['anno'])
            extra = f" (a dicembre {u['anno'] - 1} il conguaglio è stato di {'+' if cong >= 0 else '−'}{e(abs(cong))} €)"
        p.append(f"Su quei {e(u['imp_irpef'])} € gli scaglioni ripartono da zero, quindi sono tassati al 23% invece che al 43%: "
                 f"circa {e(sotto)} € in meno che il conguaglio del cedolino di dicembre riprenderà{extra}. "
                 "Non è un errore, è il meccanismo normale.")
    if ok_tfr:
        p.append(f"TFR {e(u['f_tfr_fondo'], 2)} € (lordo / 13,5"
                 + (" meno lo 0,50% INPS" if u['t_inps'] > 1 else "") + "), versato tutto a Previp.")
    if prec:
        d = u['netto'] - prec['netto']
        p.append(f"Netto {e(u['netto'], 2)} €, {'+' if d >= 0 else '−'}{e(abs(d), 2)} € rispetto alla {nome} {prec['anno']} "
                 f"(lordo {'+' if u['lordo'] >= prec['lordo'] else '−'}{e(abs(u['lordo'] - prec['lordo']), 2)} €).")
    return (f'<h2>Controllo di 13ª e 14ª</h2><div class="card"><p>{" ".join(p)}</p>'
            f'<div class="scroll"><table>{testa}{"".join(corpo)}</table></div>'
            '<p class="note">IRPEF ricalcolata = scaglioni dell\'anno divisi per 14 applicati alla mensilità, più la stessa regola '
            'sull\'eventuale imponibile ordinario del cedolino. TFR = lordo / 13,5, meno lo 0,50% dell\'imponibile INPS quando si pagano ancora i contributi. Gli scaglioni stanno in SCAGLIONI '
            '(spese/cedolini.py).</p></div>')


def _nota_mancante(m):
    s = m['stima']
    if not s:
        return 'mancante'
    t = f"mancante — dai progressivi: imponibile INPS ~{e(s['inps'], 0)} €, IRPEF ~{e(s['irpef'], 0)} €"
    if m.get('mbo_stimato'):
        t += f"; quasi certamente contiene un premio (~{e(m['mbo_stimato'])} € lordi)"
    return t


def _perche(a):
    """I punti del 'perché cresce poco', costruiti dai dati."""
    Y, anni, righe, periodi = a['anni'], list(a['anni']), a['righe'], a['periodi']
    ultimo = righe[-1]
    punti = []

    # 1. fisso
    p = periodi
    # la struttura paga base + ad personam esiste solo da dirigente
    dirig = [x for x in p if x['qualifica'] == 'Dirigente'] or p
    pb = sorted({x['chiave'][0] for x in dirig})
    storia = ' → '.join(f"{e(x['chiave'][1], 2)} € ({x['da']['lbl']})" for x in dirig)
    promo = ''
    prima = [x for x in p if x['qualifica'] and x['qualifica'] != 'Dirigente']
    if prima and dirig is not p:
        a0, a1 = prima[-1], dirig[0]
        l0, l1 = sum(a0['chiave']), sum(a1['chiave'])
        promo = (f"Fino a {a0['a']['lbl']} eri {html.escape(a0['qualifica'])}, con un lordo mensile di {e(l0, 2)} € "
                 f"(RAL {e(l0 * 14 / 1000)}k); da {a1['da']['lbl']} sei dirigente a {e(l1, 2)} € "
                 f"(<span class=\"pos\">+{pct(100 * (l1 / l0 - 1))}</span>). Da allora ")
    durate = [(x, (x['a']['anno'] - x['da']['anno']) * 12 + x['a']['mese'] - x['da']['mese'] + 1) for x in p]
    piu_lungo = max(durate, key=lambda d: d[1])
    infl = [INFLAZIONE[y] for y in range(piu_lungo[0]['da']['anno'] + 1, piu_lungo[0]['a']['anno'] + 1) if y in INFLAZIONE]
    testo_infl = (f" Negli anni pieni di quel periodo l'inflazione ISTAT è stata {', '.join(pct(i) for i in infl)}:"
                  " a stipendio fermo, il potere d'acquisto scende." if infl else '')
    punti.append(
        f"<b>La parte fissa cambia di rado.</b> {promo}{'l' if promo else 'L'}a paga base è {' / '.join(e(x, 2) for x in pb)} € "
        f"e non si è mai mossa; gli aumenti sono arrivati solo dall'<i>ad personam</i>: {storia}. Il periodo più lungo senza aumenti è stato di "
        f"<b>{piu_lungo[1]} mesi</b> ({piu_lungo[0]['da']['lbl']} – {piu_lungo[0]['a']['lbl']}), con un lordo mensile fermo a "
        f"{e(sum(piu_lungo[0]['chiave']), 2)} €.{testo_infl}")

    # 2. cuneo
    punti.append(
        f"<b>Di ogni euro di aumento lordo te ne restano circa 50 centesimi.</b> Sei nello scaglione IRPEF del 43%, a cui si "
        f"aggiungono le addizionali (Lombardia e Milano, circa il 2,5%) e i contributi INPS (9,19%, più l'1% aggiuntivo "
        f"oltre la prima fascia). L'aliquota IRPEF media effettiva va da {pct(_aliq(Y[anni[0]]))} ({anni[0]}) a "
        f"{pct(_aliq(Y[anni[-1]]))} ({anni[-1]}).")

    # 3. polizza e previdenza
    pieni = [y for y in anni if Y[y]['n'] >= 14] or anni
    pol = ', '.join(f"{e(Y[y]['sanit_tassata'])} € nel {y}" for y in pieni if Y[y]['sanit_tassata'])
    pagata = ', '.join(f"{e(Y[y]['f_polizza_sanitaria'])} €" for y in pieni)
    fine_deduz = []
    for y in pieni:
        mesi_ded = [r['mese'] for r in righe if r['anno'] == y and r['tipo'] == 'mese' and r['prev_deducibile'] > 0]
        if mesi_ded and max(mesi_ded) < 12:
            fine_deduz.append(ME[max(mesi_ded)])
    punti.append(
        "<b>Alcune voci aumentano il reddito tassato senza darti contanti.</b><ul>"
        f"<li><b>Polizza sanitaria.</b> SACE paga {pagata} l'anno ({', '.join(map(str, pieni))}), ma solo "
        f"{e(ESENZIONE_SANITARIA, 2)} € sono esenti. Il resto viene tassato come reddito: {pol}. Il tetto è annuale e a dicembre "
        "c'è il conguaglio: che la franchigia venga usata a inizio anno o distribuita sui mesi, cambia solo quando paghi, non "
        "quanto paghi in tutto l'anno.</li>"
        f"<li><b>Previdenza complementare.</b> SACE versa {e(Y[pieni[-1]]['prev_azienda'])} € l'anno, ma se ne possono dedurre al "
        f"massimo {e(DEDUCIBILITA_PREVIDENZA, 2)} €. Quando il tetto finisce "
        f"({'da ' + ' / '.join(sorted(set(fine_deduz))) if fine_deduz else 'nel corso dell’anno'}), il contributo diventa reddito "
        "tassato e il netto mensile scende.</li>"
        "<li><b>Auto aziendale.</b> Paghi una quota mensile a tuo carico, e il benefit è tassato.</li></ul>")

    # 4. contributo mutuo
    mutuo = [r for r in righe if r['c_contributo_mutuo']]
    if mutuo and (ultimo['anno'], ultimo['mese']) > (mutuo[-1]['anno'], mutuo[-1]['mese'] + 2):
        anno_max = max((y for y in anni), key=lambda y: Y[y]['c_contributo_mutuo'])
        punti.append(
            f"<b>Il contributo sugli interessi del mutuo è sparito.</b> Valeva fino a {e(Y[anno_max]['c_contributo_mutuo'])} € lordi "
            f"l'anno ({anno_max}); l'ultima quota è in {mutuo[-1]['lbl']}.")

    # 5. MBO
    if a['mbo']:
        el = '; '.join(f"{m['desc']}: {'~' if m['stimato'] else ''}{e(m['importo'])} € ({m['quando']})" for m in a['mbo'])
        quote = [m['netto'] / m['importo'] for m in a['mbo'] if m['netto'] and m['importo']]
        testo = f"<b>MBO.</b> {el}."
        if quote:
            testo += f" Netto ne arriva circa il {int(min(quote)*100)}–{int(max(quote)*100)}%."
        if len(a['mbo']) >= 2:
            d = a['mbo'][-1]['importo'] - a['mbo'][-2]['importo']
            testo += (f" L'ultimo è <span class=\"{'neg' if d < 0 else 'pos'}\">{'+' if d >= 0 else '−'}{e(abs(d))} €</span> "
                      "rispetto al precedente.")
        if any(m['stimato'] for m in a['mbo']):
            testo += " Le cifre con ~ sono stime dai progressivi: caricando il cedolino mancante diventano esatte."
        punti.append(testo)

    # 6. INPS massimale
    mass = []
    for y in anni:
        zero = [r for r in righe if r['anno'] == y and r['tipo'] == 'mese' and r['mese'] >= 7 and r['t_inps'] < 100]
        if zero:
            mass.append(f"{y} da {ME[zero[0]['mese']-1]}")
    if mass:
        punti.append(f"<b>Cosa invece ti aiuta.</b> I contributi INPS si fermano al massimale annuo ({', '.join(mass)}): "
                     "in quei mesi non paghi INPS e il netto sale. Per lo stesso motivo la 13ª di dicembre non ha INPS: "
                     "è tassata da sola (non separatamente: rientra nel reddito dell'anno), poi il conguaglio di dicembre sistema l'IRPEF.")
    return ''.join(f'<li>{p}</li>' for p in punti)


CSS = '''
.stip{--c-card:#fcfcfb;--c-fg:#0b0b0b;--c-mut:#6b6a66;--c-line:#e1e0d9;--c-acc:#2a78d6;--c-ord:#8fb3d9;--c-mbo:#2a78d6;--c-agg:#b9a3d6;--c-rimb:#e3c48f;--c-neg:#c0392b;--c-pos:#006300;--c-hl:#fff6dc;--s0:#9aa7b5;--s1:#5f87b3;--s2:#c0853a;--s3:#c0392b;color:var(--c-fg);font-size:15px;line-height:1.55}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .stip{--c-card:#1a1a19;--c-fg:#fff;--c-mut:#a3a19b;--c-line:#2c2c2a;--c-acc:#3987e5;--c-ord:#3f6286;--c-mbo:#3987e5;--c-agg:#7b65a0;--c-rimb:#9c8250;--c-neg:#e2826d;--c-pos:#0ca30c;--c-hl:#3a3420;--s0:#6f7b88;--s1:#8db6e0;--s2:#e0a95f;--s3:#e2826d}}
:root[data-theme="dark"] .stip{--c-card:#1a1a19;--c-fg:#fff;--c-mut:#a3a19b;--c-line:#2c2c2a;--c-acc:#3987e5;--c-ord:#3f6286;--c-mbo:#3987e5;--c-agg:#7b65a0;--c-rimb:#9c8250;--c-neg:#e2826d;--c-pos:#0ca30c;--c-hl:#3a3420;--s0:#6f7b88;--s1:#8db6e0;--s2:#e0a95f;--s3:#e2826d}
.stip h2{font-size:19px;margin:30px 0 10px}.stip h3{font-size:16px;margin:4px 0 6px}.stip a{color:var(--c-acc)}
.stip .intro{color:var(--c-mut);margin:0 0 18px}.stip .card{background:var(--c-card);border:1px solid var(--c-line);border-radius:12px;padding:16px 18px;margin:12px 0}
.stip .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}.stip .kpi{background:var(--c-card);border:1px solid var(--c-line);border-radius:12px;padding:12px 14px}
.stip .kpi b{display:block;font-size:21px;font-variant-numeric:tabular-nums}.stip .kpi span{color:var(--c-mut);font-size:13px}
.stip table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;font-size:14px}.stip th,.stip td{padding:5px 8px;border-bottom:1px solid var(--c-line);text-align:left}
.stip th{color:var(--c-mut);font-weight:600;font-size:12.5px}.stip .n{text-align:right;white-space:nowrap}.stip td.l{white-space:nowrap}
.stip tr.tot td{font-weight:650;border-top:1.5px solid var(--c-fg)}.stip tr.net td{color:var(--c-acc)}.stip tr.sub td{color:var(--c-mut)}.stip tr.sub td.l{padding-left:20px}.stip tr.hl td{background:var(--c-hl);font-weight:600}
.stip table.m{font-size:12.5px}.stip table.m td.b{font-weight:650}.stip tr.mbo td{background:color-mix(in srgb,var(--c-mbo) 14%,transparent)}.stip tr.agg td{background:color-mix(in srgb,var(--c-agg) 16%,transparent)}
.stip tr.yr td{font-weight:700;padding-top:14px;border-bottom:1.5px solid var(--c-fg)}.stip tr.miss td{color:var(--c-neg);font-style:italic}
.stip .scroll{overflow-x:auto}.stip svg{width:100%;height:auto;display:block}.stip .grid{stroke:var(--c-line)}.stip .sep{stroke:var(--c-mut);stroke-dasharray:2 3}.stip .ax{fill:var(--c-mut);font-size:12px}.stip .ax.sm{font-size:10px}
.stip .b-ord{fill:var(--c-ord)}.stip .b-mbo{fill:var(--c-mbo)}.stip .b-agg{fill:var(--c-agg)}.stip .b-rimb{fill:var(--c-rimb)}.stip .ln{fill:none;stroke:var(--c-neg);stroke-width:2}
.stip .s{fill:none;stroke-width:2.2}.stip .s0{stroke:var(--s0)}.stip .s1{stroke:var(--s1)}.stip .s2{stroke:var(--s2)}.stip .s3{stroke:var(--s3)}.stip .d0{fill:var(--s0)}.stip .d1{fill:var(--s1)}.stip .d2{fill:var(--s2)}.stip .d3{fill:var(--s3)}.stip .lab{font-size:13px;font-weight:650}
.stip .lg{display:flex;flex-wrap:wrap;gap:12px;font-size:13px;color:var(--c-mut);margin:0 0 8px}.stip .lg i{display:inline-block;width:12px;height:12px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.stip ol.why{padding-left:20px}.stip ol.why>li{margin:0 0 14px}.stip ol.why ul{margin:6px 0 0;padding-left:18px}.stip ol.why ul li{margin:0 0 6px}.stip .neg{color:var(--c-neg);font-weight:650}.stip .pos{color:var(--c-pos);font-weight:650}.stip .note{color:var(--c-mut);font-size:13px;margin:8px 0 0}
'''


def pagina(a, generato_il, previdenza_html='', cu_html=''):
    """Il frammento HTML della pagina (stile incluso), uguale per app e file."""
    Y, righe, anni = a['anni'], a['righe'], list(a['anni'])
    primo, ultimo = righe[0], righe[-1]
    p = a['periodi']
    ral = ' → '.join(f"{e(sum(x['chiave']) * 14 / 1000)}k" for x in p)
    quando = ', '.join(x['da']['lbl'] for x in p[1:]) or '—'
    mesi_fermo = max((x['a']['anno'] - x['da']['anno']) * 12 + x['a']['mese'] - x['da']['mese'] + 1 for x in p)
    pieni = [y for y in anni if Y[y]['n'] >= 14]
    om = a['ord_media']
    k_netto = (f"{e(om[pieni[0]])} → {e(om[pieni[-1]])} €", f"{pieni[0]} → {pieni[-1]}") if len(pieni) >= 2 else \
              (f"{e(om[anni[-1]])} €", str(anni[-1]))
    struttura = ''.join(
        f"<tr><td class=\"l\">{x['da']['lbl']} – {x['a']['lbl'] if x is not p[-1] else 'oggi'}</td>"
        f"<td class=\"l\">{html.escape(x['qualifica'] or '—')}</td>"
        f"<td class=\"n\">{e(x['chiave'][0], 2)}</td><td class=\"n\">{e(x['chiave'][1], 2)}</td>"
        f"<td class=\"n\">{e(sum(x['chiave']), 2)}</td><td class=\"n\">{e(sum(x['chiave']) * 14)}</td></tr>" for x in p)
    mancanti = ''.join(f"<li><b>{', '.join(m['nomi'])}</b>: {_nota_mancante(m)}</li>" for m in a['mancanti'])
    avvisi = ''.join(f'<li>{html.escape(x)}</li>' for x in a['avvisi'])
    return f'''<style>{CSS}</style>
<div class="stip">
<p class="intro">{len(righe)} cedolini da {primo['lbl']} a {ultimo['lbl']}, ricostruiti voce per voce. Aggiornato il {generato_il}.
Per aggiungerne altri mettili in una sottocartella di <i>03. Cedolini SACE</i> e rilancia <i>aggiorna.bat</i>.</p>
<div class="kpis">
<div class="kpi"><span>RAL contrattuale (14 × mensile)</span><b>{ral}</b><span>aumenti: {quando}</span></div>
<div class="kpi"><span>Periodo più lungo senza aumenti</span><b>{mesi_fermo} mesi</b><span>sul fisso mensile</span></div>
<div class="kpi"><span>Netto medio di un mese ordinario</span><b>{k_netto[0]}</b><span>{k_netto[1]}, senza MBO né rimborsi</span></div>
<div class="kpi"><span>Quanto ti resta di 1 € lordo in più</span><b>≈ 0,50 €</b><span>IRPEF 43% + addizionali + INPS</span></div>
</div>
<h2>Perché lo stipendio cresce poco</h2>
<div class="card"><ol class="why">{_perche(a)}</ol></div>
<h2>Struttura della retribuzione</h2>
<div class="card scroll"><table><tr><th>Periodo</th><th>Qualifica</th><th class="n">Paga base</th><th class="n">Ad personam</th><th class="n">Lordo mensile</th><th class="n">× 14 = RAL</th></tr>{struttura}</table></div>
<h2>Anno per anno</h2>
<div class="card scroll">{_tabella_anni(a)}<p class="note">* anno incompleto. Netto medio ordinario = mesi senza MBO, 13ª/14ª, rimborsi e 730.</p></div>
<div class="card scroll">{_tabella_benefit(a)}</div>
<h2>Mese per mese</h2>
<div class="card"><div class="lg"><span><i style="background:var(--c-ord)"></i>netto mese ordinario</span><span><i style="background:var(--c-mbo)"></i>mese con MBO</span><span><i style="background:var(--c-agg)"></i>13ª / 14ª</span><span><i style="background:var(--c-rimb)"></i>rimborsi trasferte/spese/730</span><span><i style="background:var(--c-neg);height:3px"></i>lordo fisso mensile</span></div>
<div class="scroll">{_grafico_cedolini(righe)}</div></div>
<div class="card"><h3>Netto di un mese ordinario, anno su anno</h3>
<p class="note">Esclusi MBO, 13ª/14ª, rimborsi, 730 e dicembre (conguaglio).</p>{_grafico_stagionale(righe, anni)}</div>
<div class="card">{_tabella_mesi(a)}<p class="note">Netto ord. = netto meno trasferte, rimborsi e 730. Polizza tassata = quota della polizza sanitaria che entra nell'imponibile. Prev. dedotta = quota della previdenza ancora deducibile.</p></div>
{_controllo_mensilita(a)}
{cu_html}
{previdenza_html}
<h2>Cosa manca</h2>
<div class="card"><ul>{mancanti or '<li>Nessun cedolino mancante nel periodo coperto.</li>'}
<li>{'Per il quadro fiscale completo mancano i 730 (rimborsi e oneri detratti)' if cu_html else 'Per il quadro fiscale completo servono le CU e i 730'}; per la storia lunga, i cedolini prima del {primo['anno']}.</li></ul>
{f'<h3>Avvisi di lettura</h3><ul>{avvisi}</ul>' if avvisi else ''}
<p class="note">{a['n_file']} PDF letti. Inflazione: ISTAT, media annua NIC.</p></div>
</div>'''


def scrivi_pagina_locale(frammento, base):
    """Salva la pagina in chiaro nella cartella dei cedolini (solo sul PC)."""
    cartelle = trova_cartelle(base)
    if not cartelle:
        return None
    percorso = os.path.join(cartelle[0], NOME_PAGINA)
    doc = ('<!doctype html><html lang="it"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           '<title>Stipendio SACE</title><style>'
           'body{margin:0;background:#f9f9f7;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}'
           '@media (prefers-color-scheme:dark){body{background:#0d0d0d}}'
           'main{max-width:1160px;margin:0 auto;padding:24px 16px 60px}h1{font-size:28px;margin:0 0 4px}'
           '@media (prefers-color-scheme:dark){h1{color:#fff}}'
           f'</style></head><body><main><h1>Stipendio SACE</h1>{frammento}</main></body></html>')
    with open(percorso, 'w', encoding='utf-8') as f:
        f.write(doc)
    return percorso
