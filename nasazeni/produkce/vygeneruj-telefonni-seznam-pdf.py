#!/usr/bin/env python3
"""Generátor tiskového PDF: Firemní telefonní seznam Polarita s.r.o. (sjednocený 4místný plán).

Čte aktuální seznam všech 20 `ai` zaměstnanců přímo z `nastroje/kanon.json` a sestaví
přehledný 2stránkový A4 dokument přes WeasyPrint do `FIREMNI-TELEFONNI-SEZNAM-POLARITA.pdf`.
"""

from __future__ import annotations

from datetime import date
import html
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
CANON_PATH = ROOT / "nastroje" / "kanon.json"
OUT_PDF = ROOT / "FIREMNI-TELEFONNI-SEZNAM-POLARITA.pdf"

OFFICES: list[tuple[str, str]] = [
    ("11", "Vedení společnosti a Governance"),
    ("12", "Marketing, reklama a obsah"),
    ("13", "E-shop, obchod, nákup a logistika"),
    ("14", "Elektro služby, projekce, rozpočty, revize a Akademie"),
    ("15", "Právo, legislativa a technické normy"),
    ("16", "Finance, fakturace a kancelář"),
    ("17", "IT, vývoj, bezpečnost a ai provoz"),
    ("18", "Lidé, personalistika, BOZP a terén"),
]

ROLE_LABELS: dict[str, str] = {
    "ceo": "Výkonný ředitel provozu (CEO)",
    "marketing": "Marketing a kampaně",
    "obsah-geo": "Obsah, SEO a GEO",
    "eshop": "Správce e-shopu a obchodu",
    "nakupci": "Nákupčí a skladová logistika",
    "projektant": "Projektant elektro",
    "rozpoctar": "Rozpočtář a kalkulace",
    "revizak": "Podpora revizí elektro",
    "skolitel": "Školitel Akademie Polarita",
    "zakazky": "Koordinace zakázek a spisů",
    "pravni-specialista": "Právní a smluvní podpora",
    "normovac": "Metodik technických norem",
    "ucetni": "Účetní a fakturační agenda",
    "tajemnik": "Tajemnice, podatelna a recepce",
    "programator": "Programátor a integrace",
    "webmaster": "Webmaster",
    "spravce-site": "Správce sítě a infrastruktury",
    "klicnik": "Bezpečnost a správa přístupů (SecOps)",
    "ai-provoz": "Správce ai provozu a registru hlídek",
    "personalista": "Personalistika, BOZP a flotila",
}


def build_html(canon: dict) -> str:
    esc = html.escape
    today = date.today().strftime("%d. %m. %Y")
    company = canon["company"]
    agents = canon["agents"]
    office_name = dict(OFFICES)

    office_rows = []
    for code, title in OFFICES:
        off_agents = [a for a in agents if a["department"] == code]
        agents_str = ", ".join(f"<code>{esc(a['id'])}</code> <span class='tag-ai'>ai</span> {esc(a['name'])}" for a in off_agents)
        office_rows.append(
            f"<tr>"
            f"<td class='c-code'><strong>{esc(code)}</strong></td>"
            f"<td>{esc(title)}</td>"
            f"<td class='c-num'><code>70{esc(code)}</code></td>"
            f"<td class='c-num'><code>80{esc(code)}</code></td>"
            f"<td class='c-num'><code>90{esc(code)}</code></td>"
            f"<td class='c-small'>{agents_str}</td>"
            f"</tr>"
        )

    agent_rows = []
    for a in agents:
        dept = a["department"]
        role = ROLE_LABELS.get(a["sysid"], a["sysid"])
        agent_rows.append(
            f"<tr>"
            f"<td class='c-num'><code class='ai-code'>{esc(a['id'])}</code></td>"
            f"<td><span class='tag-ai'>ai</span> <strong>{esc(a['name'])}</strong></td>"
            f"<td>{esc(role)} <span class='muted'>({esc(a['sysid'])})</span></td>"
            f"<td>{esc(dept)} · {esc(office_name.get(dept, ''))}</td>"
            f"</tr>"
        )

    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<title>Firemní telefonní seznam — {esc(company['name'])}</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 9mm 10mm 11mm 10mm;
    @bottom-left {{
      content: "{esc(company['name'])} · IČO {esc(company['ico'])} · Sjednocený 4místný telefonní seznam (interní provoz přes Tailscale)";
      font-family: system-ui, -apple-system, "DejaVu Sans", sans-serif;
      font-size: 7pt;
      color: #64748b;
    }}
    @bottom-right {{
      content: "Strana " counter(page) " / " counter(pages) " · Stav k {today}";
      font-family: system-ui, -apple-system, "DejaVu Sans", sans-serif;
      font-size: 7pt;
      color: #64748b;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: system-ui, -apple-system, "DejaVu Sans", sans-serif;
    color: #0f172a;
    font-size: 7.8pt;
    line-height: 1.28;
  }}
  .banner {{
    background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%);
    color: #ffffff;
    padding: 9px 13px;
    border-radius: 7px;
    margin-bottom: 8px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .banner h1 {{
    margin: 0 0 1px;
    font-size: 13.5pt;
    letter-spacing: -0.2px;
  }}
  .banner .sub {{
    font-size: 7.8pt;
    color: #cbd5e1;
  }}
  .banner .meta {{
    text-align: right;
    font-size: 7.4pt;
    color: #e2e8f0;
    line-height: 1.38;
  }}
  .quick-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 5px;
    margin-bottom: 8px;
  }}
  .qcard {{
    border: 1px solid #cbd5e1;
    border-radius: 5px;
    padding: 4.5px 7px;
    background: #f8fafc;
  }}
  .qcard.accent {{
    border-color: #2563eb;
    background: #eff6ff;
  }}
  .qcard .qnum {{
    font-family: "DejaVu Sans Mono", ui-monospace, monospace;
    font-size: 11.5pt;
    font-weight: 700;
    color: #0f172a;
    line-height: 1.1;
  }}
  .qcard.accent .qnum {{ color: #1d4ed8; }}
  .qcard .qtitle {{
    font-weight: 700;
    font-size: 7.4pt;
    margin-top: 1px;
  }}
  .qcard .qdesc {{
    font-size: 6.7pt;
    color: #475569;
  }}
  h2 {{
    font-size: 9.4pt;
    margin: 7px 0 4px;
    padding-bottom: 2px;
    border-bottom: 1.2px solid #1e3a8a;
    color: #1e3a8a;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 6px;
    font-size: 7.4pt;
  }}
  th {{
    background: #f1f5f9;
    color: #1e293b;
    text-align: left;
    padding: 3.5px 5px;
    border-bottom: 1.2px solid #cbd5e1;
    font-weight: 700;
  }}
  td {{
    padding: 2.8px 5px;
    border-bottom: 1px solid #e2e8f0;
    vertical-align: top;
  }}
  tr:nth-child(even) td {{ background: #fafcff; }}
  code {{
    font-family: "DejaVu Sans Mono", ui-monospace, monospace;
    background: #eef2ff;
    color: #1e3a8a;
    padding: 0.5px 3.5px;
    border-radius: 3px;
    font-weight: 700;
    font-size: 7.4pt;
  }}
  code.ai-code {{
    background: #ecfeff;
    color: #0e7490;
    font-size: 7.8pt;
  }}
  .c-code {{ text-align: center; width: 32px; }}
  .c-num {{ text-align: center; white-space: nowrap; width: 50px; }}
  .c-small {{ font-size: 6.9pt; color: #334155; }}
  .muted {{ color: #64748b; font-size: 7pt; }}
  .tag-ai {{
    display: inline-block;
    padding: 0.5px 3.5px;
    border-radius: 3px;
    background: #cffafe;
    color: #155e75;
    font-size: 6.4pt;
    font-weight: 700;
    vertical-align: middle;
  }}
  .tag-stat {{
    display: inline-block;
    padding: 0.5px 3.5px;
    border-radius: 3px;
    background: #dbeafe;
    color: #1e40af;
    font-size: 6.4pt;
    font-weight: 700;
    vertical-align: middle;
  }}
  .page-break {{ page-break-before: always; }}
  .info-box {{
    border: 1px solid #bfdbfe;
    background: #eff6ff;
    border-radius: 5px;
    padding: 6px 8px;
    margin-top: 6px;
    font-size: 7.2pt;
  }}
  .info-box strong {{ color: #1e3a8a; }}
  .cols {{
    display: flex;
    gap: 8px;
    margin-top: 5px;
  }}
  .cols > div {{
    flex: 1;
    border: 1px solid #dbe4ef;
    border-radius: 5px;
    padding: 5.5px 8px;
    background: #f8fafc;
    font-size: 7.1pt;
  }}
  .cols h3 {{
    margin: 0 0 3px;
    font-size: 7.9pt;
    color: #0f172a;
  }}
  ul {{ margin: 2px 0 0 13px; padding: 0; }}
  li {{ margin-bottom: 1.5px; }}
</style>
</head>
<body>

<div class="banner">
  <div>
    <h1>Firemní telefonní seznam · {esc(company['name'])}</h1>
    <div class="sub">Jednotný 4místný číslovací a telefonní plán (osobní číslo = telefonní klapka v ústředně Asterisk)</div>
  </div>
  <div class="meta">
    IČO: {esc(company['ico'])} · DIČ: {esc(company['dic'])}<br>
    Pobočka: {esc(company['branch'])} · Ústředna: firma.polarita.cz<br>
    Verze dokumentace {esc(canon['version'])} · {today}
  </div>
</div>

<div class="quick-grid">
  <div class="qcard accent">
    <div class="qnum">+420 217 217 313</div>
    <div class="qtitle">Veřejná · Jednatel (1001)</div>
    <div class="qdesc">Odorik 796321 · odchozí výchozí / *1</div>
  </div>
  <div class="qcard accent">
    <div class="qnum">+420 217 217 314</div>
    <div class="qtitle">Veřejná · Recepce (1000)</div>
    <div class="qdesc">Odorik 796322 · odchozí *2 · noc 3602</div>
  </div>
  <div class="qcard accent">
    <div class="qnum">+420 217 217 315</div>
    <div class="qtitle">Veřejná · Servis (9900)</div>
    <div class="qdesc">Odorik 796323 · odchozí *3 · Odd. 14</div>
  </div>
  <div class="qcard accent">
    <div class="qnum">1000 / 1001</div>
    <div class="qtitle">Recepce / Václav Šercl</div>
    <div class="qdesc">Interní recepce → 1001 → 9999</div>
  </div>
  <div class="qcard">
    <div class="qnum">9000</div>
    <div class="qtitle">Echo test (zvuk)</div>
    <div class="qdesc">Ověření mikrofonu a sluchátka</div>
  </div>
  <div class="qcard">
    <div class="qnum">9001 / 9002</div>
    <div class="qtitle">Hlasové schránky</div>
    <div class="qdesc">9001 vlastní · 9002 společná 9999</div>
  </div>
  <div class="qcard">
    <div class="qnum">8000</div>
    <div class="qtitle">Celofiremní porada</div>
    <div class="qdesc">Konferenční místnost (až 25 osob)</div>
  </div>
  <div class="qcard">
    <div class="qnum">3000 / 3101</div>
    <div class="qtitle">ai Recepce / ai CEO</div>
    <div class="qdesc">3000 → 3602 · 3101 Marek Kovář</div>
  </div>
</div>

<h2>1. Přehled 4místného číslovacího plánu (1000–9999)</h2>
<table>
  <thead>
    <tr><th style="width:92px">Rozsah</th><th style="width:175px">Skupina</th><th>Pravidlo a použití</th></tr>
  </thead>
  <tbody>
    <tr><td><code>1000</code></td><td><strong>Hlavní recepce firmy</strong></td><td>Obecná linka firmy (při nepřijetí přepojí do celofiremního záznamníku <code>9999</code>; DDI koncovka <code>...00</code>).</td></tr>
    <tr><td><code>1001–1099</code></td><td><strong>Kmenoví živí zaměstnanci</strong></td><td>Statutár <code>STAT-1001</code> a zaměstnanci <code>EMP-1002+</code> centrály <code>CZ-101</code> (1:1 pro budoucí blok 100 veřejných čísel).</td></tr>
    <tr><td><code>2000–2999</code></td><td><strong>Budoucí pobočky</strong></td><td>Rezerva pro další provozovny a pobočky (<code>CZ-102</code> a další).</td></tr>
    <tr><td><code>3000</code>, <code>3101–3899</code></td><td><strong>ai zaměstnanci (<code>3KPP</code>)</strong></td><td><code>3</code> = ai zaměstnanec, <code>K</code> (<code>1–8</code>) = kancelář <code>11–18</code>, <code>PP</code> = pořadí. Přímý hlasový diktát (připraveno pro živý hlas).</td></tr>
    <tr><td><code>4000–4999</code></td><td><strong>Rezerva</strong></td><td>Budoucí projekty, dceřiné firmy a další odborná oddělení (<code>19+</code>).</td></tr>
    <tr><td><code>5001–5999</code></td><td><strong>Brigádníci &amp; externisté</strong></td><td><code>5001–5499</code> brigádníci (<code>BRI</code>), <code>5501–5999</code> externí partneři / OSVČ (<code>SUB</code>).</td></tr>
    <tr><td><code>6001–6999</code></td><td><strong>Zařízení a prostory</strong></td><td><code>6001–6099</code> dveřní vrátníky / brány, <code>6101–6199</code> dílny, sklady a zasedací místnosti.</td></tr>
    <tr><td><code>7011–7018</code></td><td><strong>Skupiny kanceláří</strong></td><td>Vytočením zvoní celá kancelář <code>11–18</code>; při nepřijetí automaticky spadne do jejího záznamníku <code>9011–9018</code>.</td></tr>
    <tr><td><code>8000</code>, <code>8011–8018</code></td><td><strong>Konference / porady</strong></td><td><code>8000</code> celofiremní porada, <code>8011–8018</code> poradní místnosti jednotlivých kanceláří <code>11–18</code>.</td></tr>
    <tr><td><code>9000–9999</code></td><td><strong>Servis a záznamníky</strong></td><td><code>9000</code> echo test · <code>9001</code> vlastní schránka · <code>9002</code> poslech <code>9999</code> · <code>9011–9018</code> záznamníky kanceláří · <code>9099</code> dohled · <code>9900</code> rezerva pohotovost · <code>9999</code> celofiremní záznamník.</td></tr>
  </tbody>
</table>

<h2>2. Kanceláře 11–18 (jednotná logika: 70xx volání · 80xx porada · 90xx záznamník)</h2>
<table>
  <thead>
    <tr>
      <th class="c-code">Kanc.</th>
      <th style="width:205px">Oddělení</th>
      <th class="c-num">Volat</th>
      <th class="c-num">Porada</th>
      <th class="c-num">Záznamník</th>
      <th>ai kolegové v kanceláři</th>
    </tr>
  </thead>
  <tbody>
    {''.join(office_rows)}
  </tbody>
</table>

<div class="page-break"></div>

<h2>3. Živé vedení a zaměstnanci (1xxx / 5xxx)</h2>
<table>
  <thead>
    <tr><th class="c-num">Klapka</th><th style="width:185px">Jméno</th><th>Role a typ</th><th style="width:170px">Kancelář / pobočka</th></tr>
  </thead>
  <tbody>
    <tr>
      <td class="c-num"><code>1001</code></td>
      <td><strong>Václav Šercl</strong> <span class="tag-stat">STAT</span></td>
      <td>Jednatel a odborný garant elektro (<code>vaclav.sercl@polarita.cz</code> · veřejná <code>+420 217 217 313</code>)</td>
      <td>11 · Vedení společnosti (<code>CZ-101</code>)</td>
    </tr>
    <tr>
      <td class="c-num"><code>1002–1099</code></td>
      <td class="muted">Další kmenoví zaměstnanci</td>
      <td class="muted">Přidělováno při nástupu na <code>/muj-profil</code> (osobní číslo = SIP klapka)</td>
      <td class="muted">Pobočka <code>CZ-101</code></td>
    </tr>
    <tr>
      <td class="c-num"><code>5001–5999</code></td>
      <td class="muted">Brigádníci (<code>BRI</code>) &amp; partneři (<code>SUB</code>)</td>
      <td class="muted"><code>5001–5499</code> brigádníci · <code>5501–5999</code> externí partneři / OSVČ</td>
      <td class="muted">Dle zakázky / pobočky</td>
    </tr>
  </tbody>
</table>

<h2>4. Všech 20 ai zaměstnanců — osobní čísla sjednocená s telefonem (3101–3801)</h2>
<table>
  <thead>
    <tr><th class="c-num">Číslo / klapka</th><th style="width:175px">Jméno</th><th>Role a systémové ID</th><th style="width:195px">Kancelář</th></tr>
  </thead>
  <tbody>
    {''.join(agent_rows)}
  </tbody>
</table>

<div class="cols">
  <div>
    <h3>Jak nastavit firemní telefon (Linphone — 1 QR kód)</h3>
    <ul>
      <li>Na mobilu nebo počítači mějte zapnutou VPN <strong>Tailscale</strong>.</li>
      <li>Otevřete svůj osobní profil: <code>https://firma.polarita.cz/</code>.</li>
      <li>Klikněte na <strong>„Vygenerovat jednorázový QR kód pro Linphone“</strong> (platí 5 minut, po 1 načtení se zničí).</li>
      <li>V aplikaci <strong>Linphone</strong> na přihlašovací obrazovce zvolte <strong>Načíst QR kód</strong> a namiřte na obrazovku.</li>
      <li>Ověřte zvuk vytočením <code>9000</code> (echo test).</li>
    </ul>
  </div>
  <div>
    <h3>Jak ovládat záznamníky (9001 a 9002)</h3>
    <ul>
      <li><strong><code>9001</code></strong> — poslech vlastní schránky · <strong><code>9002</code></strong> — poslech společného záznamníku <code>9999</code>.</li>
      <li>PIN zjistíte na <code>/muj-profil</code> tlačítkem <strong>„Zobrazit PIN schránky“</strong>; v hovoru zadejte <code>PIN#</code>.</li>
      <li><strong><code>1</code></strong> přehrát nové zprávy · <strong><code>5</code></strong> zopakovat · <strong><code>7</code></strong> smazat · <strong><code>9</code></strong> uložit · <strong><code>#</code></strong> ukončit.</li>
      <li>Ztráta telefonu? Na <code>/muj-profil</code> jedním klikem otočte SIP heslo.</li>
    </ul>
  </div>
</div>

<div class="info-box">
  <strong>Bezpečnost a soukromí:</strong> Interní telefony se připojují výhradně uvnitř šifrované firemní sítě <strong>Tailscale</strong>; veřejná čísla (<code>+420 217 217 313</code> Jednatel, <code>+420 217 217 314</code> Recepce, <code>+420 217 217 315</code> Servis) běží přes odchozí SIP Trunk Odorik (<code>0</code> otevřených veřejných příchozích portů). Vnější a recepční hovory a diktáty jsou nahrávány dle provozního řádu Polarita s.r.o.; vnitřní hovory a hlas zaměstnance nikdy nepodléhají emoční analýze.
</div>

</body>
</html>
"""


def main() -> int:
    import weasyprint

    canon = json.loads(CANON_PATH.read_text(encoding="utf-8"))
    html_text = build_html(canon)
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT_PDF
    weasyprint.HTML(string=html_text, base_url=str(ROOT)).write_pdf(str(out))
    print(f"[OK] Vygenerováno PDF: {out} ({out.stat().st_size} bajtů)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
