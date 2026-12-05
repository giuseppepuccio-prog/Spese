"""Previdenza complementare (fondo Previp): versamenti, valore e rendimento.

Fonti:
- l'export "contribuzioneReport.xlsx" scaricato da Previp
  (Estratto conto > Contribuzione), messo in una cartella dei cedolini o in
  una cartella con "previd" nel nome. Se ce n'e' piu' d'uno vale il piu'
  recente: ogni export contiene tutta la storia.
- il valore della posizione, che l'export non riporta: va scritto a mano in
  data/config_personale.json, chiave "previdenza" -> "valori".

I versamenti vengono confrontati mese per mese con i cedolini: ogni mese il
fondo deve ricevere TFR (006844) + contributo SACE (002842...), riferiti al
mese di competenza.
"""
import collections
import datetime as dt
import html
import os

import openpyxl

from spese.cedolini import ME, e, trova_cartelle

COLONNE = ('Data valuta', 'Data Competenza', 'Ragione Sociale', 'Importo')


def _cartelle(base):
    cart = list(trova_cartelle(base))
    if os.path.isdir(base):
        cart += [os.path.join(base, d) for d in sorted(os.listdir(base))
                 if 'previd' in d.lower() and os.path.isdir(os.path.join(base, d))]
    return cart


def trova_report(base):
    trovati = []
    for cartella in _cartelle(base):
        for radice, _, files in os.walk(cartella):
            for f in files:
                if f.lower().endswith('.xlsx') and 'contribuz' in f.lower() and not f.startswith('~$'):
                    trovati.append(os.path.join(radice, f))
    return sorted(trovati, key=os.path.getmtime)


def leggi_report(percorso):
    ws = openpyxl.load_workbook(percorso, data_only=True).active
    righe = ws.iter_rows(values_only=True)
    testa = [str(c).strip() if c else '' for c in next(righe)]
    if not all(c in testa for c in COLONNE):
        raise ValueError('colonne attese non trovate: ' + ', '.join(COLONNE))
    i = {c: testa.index(c) for c in COLONNE}
    out = []
    for r in righe:
        val, comp, imp = r[i['Data valuta']], r[i['Data Competenza']], r[i['Importo']]
        if not isinstance(val, dt.datetime) or not isinstance(comp, dt.datetime) or imp is None:
            continue
        out.append({'valuta': val.date(), 'anno': comp.year, 'mese': comp.month,
                    'azienda': (r[i['Ragione Sociale']] or '').strip(), 'importo': float(imp)})
    return sorted(out, key=lambda v: (v['anno'], v['mese'], v['valuta']))


def xirr(flussi, data_fine, valore):
    """Rendimento annuo composto che porta i versamenti al valore finale."""
    def scarto(r):
        return sum(a * (1 + r) ** ((data_fine - d).days / 365.25) for d, a in flussi) - valore
    lo, hi = -0.9, 1.0
    if scarto(lo) * scarto(hi) > 0:
        return None
    for _ in range(200):
        m = (lo + hi) / 2
        if scarto(m) > 0:
            hi = m
        else:
            lo = m
    return m


def _valori(conf):
    out = []
    for v in (conf or {}).get('valori', []):
        try:
            out.append((dt.date.fromisoformat(v['data']), float(v['valore'])))
        except (KeyError, ValueError, TypeError):
            continue
    return sorted(out)


def analizza(base, righe_cedolini, conf):
    report = trova_report(base)
    if not report:
        return None
    vers = leggi_report(report[-1])
    if not vers:
        return None
    avvisi = []
    if len(report) > 1:
        avvisi.append(f'Trovati {len(report)} export, uso il più recente: {os.path.basename(report[-1])}')

    # cedolini: quanto doveva arrivare al fondo, per mese di competenza
    ced = collections.defaultdict(lambda: [0.0, 0.0])
    for r in righe_cedolini or []:
        ced[(r['anno'], r['mese'])][0] += r.get('f_tfr_fondo', 0)
        ced[(r['anno'], r['mese'])][1] += r.get('f_prev_azienda', 0)
    fondo = collections.defaultdict(float)
    for v in vers:
        fondo[(v['anno'], v['mese'])] += v['importo']

    ultimo_fondo = max(fondo)
    controllo = {'ok': 0, 'diversi': [], 'in_arrivo': [], 'senza_cedolino': []}
    if ced:
        primo_ced = min(ced)
        for k in sorted(set(ced) | {k for k in fondo if k >= primo_ced}):
            atteso = sum(ced[k]) if k in ced else None
            arrivato = fondo.get(k)
            if atteso is None:
                controllo['senza_cedolino'].append(k)
            elif arrivato is None:
                (controllo['in_arrivo'] if k > ultimo_fondo else controllo['diversi']).append((k, atteso, 0.0))
            elif abs(atteso - arrivato) > 0.05:
                controllo['diversi'].append((k, atteso, arrivato))
            else:
                controllo['ok'] += 1

    # anno per anno
    anni = collections.OrderedDict()
    for v in vers:
        y = anni.setdefault(v['anno'], {'versato': 0.0, 'n': 0, 'aziende': [], 'tfr': 0.0, 'azienda': 0.0})
        y['versato'] += v['importo']
        y['n'] += 1
        if v['azienda'] not in y['aziende']:
            y['aziende'].append(v['azienda'])
    for a, y in anni.items():
        mesi = {k for k in fondo if k[0] == a}
        # divisione TFR / azienda solo se i cedolini coprono tutti i mesi dell'anno
        y['diviso'] = bool(mesi) and all(k in ced for k in mesi)
        if y['diviso']:
            y['tfr'] = sum(ced[k][0] for k in mesi)
            y['azienda'] = sum(ced[k][1] for k in mesi)

    totale = sum(v['importo'] for v in vers)
    valori = _valori(conf)
    storico = []
    for d, val in valori:
        flussi = [(v['valuta'], v['importo']) for v in vers if v['valuta'] <= d]
        versato = sum(a for _, a in flussi)
        storico.append({'data': d, 'valore': val, 'versato': versato,
                        'guadagno': val - versato, 'xirr': xirr(flussi, d, val)})
    durata = (sum(v['importo'] * (dt.date.today() - v['valuta']).days for v in vers)
              / totale / 365.25) if totale else 0
    if valori and valori[-1][0] < ultimo_fondo_data(vers):
        avvisi.append('Il valore della posizione è più vecchio dell\'ultimo versamento: aggiornalo in config_personale.json')
    return {'file': os.path.basename(report[-1]), 'vers': vers, 'anni': anni, 'totale': totale,
            'controllo': controllo, 'storico': storico, 'linea': (conf or {}).get('linea', ''),
            'durata': durata, 'avvisi': avvisi, 'primo': vers[0], 'ultimo': vers[-1]}


def ultimo_fondo_data(vers):
    return max(v['valuta'] for v in vers)


# =============================================================================
# PAGINA
# =============================================================================

def _nome(ragione_sociale):
    parole = ragione_sociale.title().split()
    forme = {'Spa': 'SpA', 'Sa': 'SA', 'Srl': 'Srl', 'Sace': 'SACE', 'Societe': 'Société'}
    return ' '.join(forme.get(w, w) for w in parole)


def _lbl(k):
    return f"{ME[k[1] - 1]} {k[0]}"


def _pct(x, dec=2):
    return '—' if x is None else f"{e(100 * x, dec)}%"


def _grafico(p):
    anni = list(p['anni'].items())
    W, H, L, B, T = 1100, 260, 52, 30, 14
    mx = max(y['versato'] for _, y in anni)
    passo = 5000
    mx = int(mx / passo + 1) * passo
    bw = (W - L - 10) / len(anni)
    yv = lambda v: T + (H - T - B) * (1 - v / mx)
    g = []
    for t in range(0, mx + 1, passo):
        g.append(f'<line x1="{L}" x2="{W-10}" y1="{yv(t):.1f}" y2="{yv(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{yv(t)+4:.1f}" class="ax" text-anchor="end">{e(t/1000)}k</text>')
    for i, (a, y) in enumerate(anni):
        x = L + i * bw + 3
        w = bw - 6
        if y['diviso']:
            pezzi = [(y['tfr'], 'b-ord', 'TFR'), (y['azienda'], 'b-mbo', 'contributo azienda')]
        else:
            pezzi = [(y['versato'], 'b-agg', 'versato (TFR + azienda)')]
        base = 0
        for v, cls, nome in pezzi:
            tip = html.escape(f"{a}: {nome} {e(v)} € — totale {e(y['versato'])} €")
            g.append(f'<rect x="{x:.1f}" y="{yv(base+v):.1f}" width="{w:.1f}" height="{yv(base)-yv(base+v):.1f}" class="{cls}"><title>{tip}</title></rect>')
            base += v
        g.append(f'<text x="{x+w/2:.1f}" y="{H-10}" class="ax sm" text-anchor="middle">{str(a)[2:]}</text>')
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Versamenti al fondo pensione per anno">{"".join(g)}</svg>'


def sezione(p):
    """Frammento HTML della sezione, dentro la pagina Stipendio (usa il suo stile)."""
    c, st = p['controllo'], p['storico']
    ultimo = st[-1] if st else None
    if ultimo:
        k_valore = (f"{e(ultimo['valore'])} €", f"al {ultimo['data'].strftime('%d/%m/%Y')}"
                    + (f" · {html.escape(p['linea'])}" if p['linea'] else ''))
        k_guad = (f"{'+' if ultimo['guadagno'] >= 0 else ''}{e(ultimo['guadagno'])} €",
                  f"{_pct(ultimo['guadagno'] / ultimo['versato'], 1)} sul versato")
        k_xirr = (_pct(ultimo['xirr']), f"annuo, già al netto di costi e tasse · durata media {e(p['durata'], 1)} anni")
    else:
        k_valore = k_guad = k_xirr = ('—', 'manca il valore della posizione')
    pieni = [a for a, y in p['anni'].items() if y['n'] >= 12 and y['diviso']]
    kpi_anno = ''
    if pieni:
        y = p['anni'][pieni[-1]]
        kpi_anno = (f'<div class="kpi"><span>Versato nel {pieni[-1]}</span><b>{e(y["versato"])} €</b>'
                    f'<span>TFR {e(y["tfr"])} + SACE {e(y["azienda"])}</span></div>')

    righe, cum = [], 0.0
    for a, y in p['anni'].items():
        cum += y['versato']
        righe.append(
            f"<tr><td class=\"l\">{a}{'*' if y['n'] < 12 else ''}</td>"
            f"<td class=\"l\">{html.escape(' / '.join(_nome(x) for x in y['aziende']))}</td>"
            f"<td class=\"n\">{e(y['tfr']) if y['diviso'] else '—'}</td>"
            f"<td class=\"n\">{e(y['azienda']) if y['diviso'] else '—'}</td>"
            f"<td class=\"n b\">{e(y['versato'])}</td><td class=\"n\">{e(cum)}</td></tr>")
    tab_anni = ('<table><tr><th>Anno</th><th>Datore</th><th class="n">TFR</th><th class="n">Contributo azienda</th>'
                f'<th class="n">Versato</th><th class="n">Versato cumulato</th></tr>{"".join(righe)}</table>')

    # controllo con i cedolini
    if c['ok'] or c['diversi'] or c['in_arrivo']:
        punti = [f"<li><span class=\"pos\">{c['ok']} mesi tornano al centesimo</span> "
                 "(TFR + contributo SACE nel cedolino = versamento registrato dal fondo).</li>"]
        for k, att, arr in c['diversi']:
            punti.append(f"<li><span class=\"neg\">{_lbl(k)}</span>: dal cedolino {e(att, 2)} €, "
                         f"al fondo {e(arr, 2)} € (differenza {e(arr - att, 2)} €).</li>")
        for k, att, _ in c['in_arrivo']:
            punti.append(f"<li>{_lbl(k)}: {e(att, 2)} € in busta, non ancora nel fondo "
                         "(Previp lo registra il mese dopo).</li>")
        if c['senza_cedolino']:
            punti.append('<li>Versamenti senza cedolino da confrontare: '
                         + ', '.join(_lbl(k) for k in c['senza_cedolino']) + '.</li>')
        controllo = f'<ul>{"".join(punti)}</ul>'
    else:
        controllo = '<p>Nessun mese in comune con i cedolini letti.</p>'

    storico = ''
    if len(st) > 1:
        storico = ('<h3>Valore nel tempo</h3><table><tr><th>Data</th><th class="n">Valore</th><th class="n">Versato</th>'
                   '<th class="n">Guadagno</th><th class="n">Rendimento annuo</th></tr>'
                   + ''.join(f"<tr><td class=\"l\">{s['data'].strftime('%d/%m/%Y')}</td><td class=\"n\">{e(s['valore'])}</td>"
                             f"<td class=\"n\">{e(s['versato'])}</td><td class=\"n\">{e(s['guadagno'])}</td>"
                             f"<td class=\"n\">{_pct(s['xirr'])}</td></tr>" for s in st) + '</table>')
    avvisi = ''.join(f'<li>{html.escape(x)}</li>' for x in p['avvisi'])
    pr, ul = p['primo'], p['ultimo']
    return f'''<h2>Previdenza complementare (Previp)</h2>
<div class="kpis">
<div class="kpi"><span>Valore della posizione</span><b>{k_valore[0]}</b><span>{k_valore[1]}</span></div>
<div class="kpi"><span>Versato in totale</span><b>{e(p['totale'])} €</b><span>{len(p['vers'])} versamenti, {ME[pr['mese']-1]} {pr['anno']} – {ME[ul['mese']-1]} {ul['anno']}</span></div>
<div class="kpi"><span>Guadagno</span><b>{k_guad[0]}</b><span>{k_guad[1]}</span></div>
<div class="kpi"><span>Rendimento effettivo</span><b>{k_xirr[0]}</b><span>{k_xirr[1]}</span></div>
{kpi_anno}
</div>
<div class="card"><div class="lg"><span><i style="background:var(--c-ord)"></i>TFR</span><span><i style="background:var(--c-mbo)"></i>contributo azienda</span><span><i style="background:var(--c-agg)"></i>versato (senza cedolini per dividerlo)</span></div>
{_grafico(p)}</div>
<div class="card scroll">{tab_anni}<p class="note">* anno incompleto. TFR e contributo azienda vengono dai cedolini, quindi ci sono solo per gli anni coperti. Gli anni sono quelli di competenza: il fondo incassa il mese dopo.</p></div>
<div class="card"><h3>Controllo con i cedolini</h3>{controllo}
<p class="note">Il rendimento effettivo tiene conto di quando è entrato ogni versamento (tasso interno di rendimento). Il valore della posizione va aggiornato a mano in <i>data/config_personale.json</i> → <i>previdenza</i> → <i>valori</i>, leggendolo su Previp (Estratto conto → Posizione previdenziale); i versamenti dall'export <i>{html.escape(p['file'])}</i> (Estratto conto → Contribuzione).</p>
{storico}{f'<h3>Avvisi</h3><ul>{avvisi}</ul>' if avvisi else ''}</div>'''
