# -*- coding: utf-8 -*-
"""
Generátor manažerského PDF z dokumentu 07-MASTER-PLAN-ROZVOJE-ERP-A-HLASOVE-KOMUNIKACE-2026.md.
Čte kanonické hodnoty přímo z nastroje/kanon.json a sestavuje tiskové A4 PDF přes WeasyPrint.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import markdown
import weasyprint

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CANON = json.loads((HERE / "kanon.json").read_text(encoding="utf-8"))
SRC_MD = ROOT / "07-MASTER-PLAN-ROZVOJE-ERP-A-HLASOVE-KOMUNIKACE-2026.md"
OUT_PDF = ROOT / "07-MASTER-PLAN-ROZVOJE-ERP-A-HLASOVE-KOMUNIKACE-2026.pdf"

VER = CANON["version"]
TAG = CANON["release_tag"]
BUDGET = CANON["budget_total_usd"]
COMP = CANON["company"]

ARCH_SVG = """
<div class="svg-wrap">
  <svg viewBox="0 0 820 350" xmlns="http://www.w3.org/2000/svg" width="100%" role="img" aria-label="Cílová architektura Polarita">
    <defs>
      <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="#1e3a5f"/>
      </marker>
    </defs>

    <!-- Top row: External DMZ & Internal Users -->
    <rect x="10" y="10" width="385" height="78" rx="8" fill="#fef3c7" stroke="#d97706" stroke-width="1.4"/>
    <text x="22" y="29" font-size="10.5" font-weight="700" fill="#92400e">EXTERNÍ VSTUPY · zóna dmz_edge</text>
    <text x="22" y="45" font-size="9.2" fill="#1f2937">• Veřejný český SIP Trunk (HD Voice / G.722 · M-10)</text>
    <text x="22" y="59" font-size="9.2" fill="#1f2937">• polarita.cz &amp; polarita.eu (Chatwoot + volit. read-only hlas · M-17)</text>
    <text x="22" y="73" font-size="9.2" fill="#1f2937">• Aktivní SVJ portál (per-building ACL) · 1-klik termíny (M-15, M-16)</text>

    <rect x="425" y="10" width="385" height="78" rx="8" fill="#dbeafe" stroke="#1d4ed8" stroke-width="1.4"/>
    <text x="437" y="29" font-size="9.6" font-weight="700" fill="#1e3a8a">INTERNÍ UŽIVATELÉ · Headscale VPN + Keycloak SSO (YubiKey)</text>
    <text x="437" y="45" font-size="9.2" fill="#1f2937">• Kokpit firma.polarita.cz: Cmd+K (pg_search) + KPI (M-02)</text>
    <text x="437" y="59" font-size="9.2" fill="#1f2937">• Živá ai sekretářka 3602 / 3101 + Proactive Video z mobilu (M-05)</text>
    <text x="437" y="73" font-size="9.2" fill="#1f2937">• Offline-first terénní PWA + VAN-* sklad + GS1 + terminál S4 (M-13, M-14)</text>

    <!-- Arrows down to backbone -->
    <line x1="202" y1="88" x2="202" y2="108" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>
    <line x1="617" y1="88" x2="617" y2="108" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>

    <!-- Middle band: Voice & Comm Backbone -->
    <rect x="10" y="110" width="800" height="62" rx="8" fill="#0f2744" stroke="#0f2744" stroke-width="1.4"/>
    <text x="24" y="129" font-size="10.8" font-weight="700" fill="#ffffff">KOMUNIKAČNÍ A HLASOVÁ PÁTEŘ · zóna app_internal</text>
    <text x="24" y="146" font-size="9.2" fill="#e2e8f0">• Asterisk (stereo MixMonitor = 0 % DER + ConfBridge 8000) · voice-agent (AVA AudioSocket → Vertex ai EU gemini-4-live / translate, ZDR)</text>
    <text x="24" y="161" font-size="9.2" fill="#bfdbfe">• Deterministický P1 dispečink (112/150 + attended_transfer + DTMF 1/2) · Zulip (#11–#18) · Stalwart Mail · Chatwoot CE · ISDS w9bbdva</text>

    <!-- Arrows down to Airgap & Governance -->
    <line x1="202" y1="172" x2="202" y2="192" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>
    <line x1="617" y1="172" x2="617" y2="192" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>

    <!-- Two boxes: Air-gap & Governance -->
    <rect x="10" y="194" width="385" height="72" rx="8" fill="#ecfdf5" stroke="#059669" stroke-width="1.4"/>
    <text x="22" y="212" font-size="10.2" font-weight="700" fill="#065f46">AIR-GAP ZPRACOVÁNÍ · sandbox_airgap (eth0 none)</text>
    <text x="22" y="227" font-size="9.1" fill="#1f2937">• NVIDIA Parakeet-TDT-0.6B-v3 (6,8 % CZ WER · M-04) + FECT 3D</text>
    <text x="22" y="241" font-size="9.1" fill="#1f2937">• Silero VAD + librosa (Kanál R = FAIL_CLOSED, 0 % emoční analýza)</text>
    <text x="22" y="255" font-size="9.1" fill="#1f2937">• Scriberr (Moodle učebny + porady, bez otisků · M-22) · Dangerzone</text>

    <rect x="425" y="194" width="385" height="72" rx="8" fill="#f5f3ff" stroke="#6d28d9" stroke-width="1.4"/>
    <text x="437" y="212" font-size="10.2" font-weight="700" fill="#4c1d95">ORCHESTRACE, GOVERNANCE A CI · app_internal</text>
    <text x="437" y="227" font-size="9.1" fill="#1f2937">• Paperclip (20 ai: 3101–3801, pevný strop 470 USD / měsíc)</text>
    <text x="437" y="241" font-size="9.1" fill="#1f2937">• polarita-agent-brana (validate_only, Spoken CaMeL, Decisions)</text>
    <text x="437" y="255" font-size="9.1" fill="#1f2937">• Gitea CI: AigisCode + git worktree + Worker/Judge + Eval S2 + S6</text>

    <!-- Arrows down to Data Vault -->
    <line x1="202" y1="266" x2="202" y2="284" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>
    <line x1="617" y1="266" x2="617" y2="284" stroke="#1e3a5f" stroke-width="1.6" marker-end="url(#arr)"/>

    <!-- Bottom band: Data Vault -->
    <rect x="10" y="286" width="800" height="56" rx="8" fill="#f1f5f9" stroke="#334155" stroke-width="1.4"/>
    <text x="24" y="304" font-size="10.4" font-weight="700" fill="#0f172a">DATOVÉ JÁDRO A PAMĚŤ · zóna data_vault (PostgreSQL: 6 doménových + 9 servisních DB · 0× MySQL/MongoDB)</text>
    <text x="24" y="320" font-size="9.1" fill="#1f2937">• db_erp_lhutnik (Klient/SVJ/Objekt, 360° Stream, kalibrace, 4 osy zakázky, 13týdenní cash-flow, kusovníky BOM, OCR → ORG-UOL)</text>
    <text x="24" y="334" font-size="9.1" fill="#1f2937">• db_eshop (WMS + VAN-*) · db_akademie (Moodle + .vtt + waitlist) · SilverBullet Vault · Paperless-ngx · OpenBao · Restic (--append-only)</text>
  </svg>
</div>
"""


def render_body(md_text: str) -> str:
    """Převede Markdown dokumentu na HTML a nahradí ASCII schéma vektorovým SVG."""
    # Odstranit první H1 (máme vlastní krycí banner)
    lines = md_text.splitlines()
    if lines and lines[0].startswith("# "):
        md_text = "\n".join(lines[1:]).lstrip()

    # Nahradit ASCII diagram blokem s markerem pro SVG
    marker = "<!--POLARITA_ARCH_SVG-->"
    md_text = re.sub(r"```text\n.*?```", marker, md_text, count=1, flags=re.DOTALL)

    # Převést interní relativní odkazy na čistý kódový text (pro samostatné tiskové PDF)
    md_text = re.sub(r"\[`([^`]+)`\]\(\./[^)]+\)", r"`\1`", md_text)
    md_text = re.sub(r"\[([^\]]+)\]\(\./[^)]+\)", r"**\1**", md_text)

    html = markdown.markdown(
        md_text,
        extensions=["tables", "fenced_code", "sane_lists"],
    )
    html = html.replace(f"<p>{marker}</p>", ARCH_SVG).replace(marker, ARCH_SVG)

    # Udržet hlavičku každé vlny (<h3> + odstavec „Cíl Vlny“) pohromadě s první kartou kroku
    html = re.sub(
        r"(<h3>(?:Fáze|Vlna).*?</h3>\s*(?:<p><em>Cíl Vlny.*?</p>)?)",
        r'<div class="wave-head">\1</div>',
        html,
        flags=re.DOTALL,
    )

    # Zabalit každý blok „#### Krok M-XX“ do čisté karty se zákazem rozlomení uvnitř
    parts = re.split(r"(<h4>Krok <code>M-\d+</code>.*?</h4>)", html, flags=re.DOTALL)
    rebuilt: list[str] = [parts[0]]
    idx = 1
    while idx < len(parts):
        heading = parts[idx]
        content = parts[idx + 1] if idx + 1 < len(parts) else ""
        # Oddělit případný následující nadpis vyšší úrovně (h2 / h3 / wave-head / hr) z obsahu karty
        split_next = re.split(r"(<(?:h2|h3|hr)\b|<div class=\"wave-head\">)", content, maxsplit=1)
        card_body = split_next[0]
        trailing = "".join(split_next[1:]) if len(split_next) > 1 else ""
        rebuilt.append(f'<div class="step-card">{heading}{card_body}</div>{trailing}')
        idx += 2
    return "".join(rebuilt)


def build_html(body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="utf-8">
<title>Master plán rozvoje ERP a hlasové komunikace · {COMP['name']} (Verze {VER})</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 15mm 13mm 16mm 13mm;
    @top-left {{
      content: "POLARITA s.r.o. · Master plán rozvoje ERP & hlasové komunikace";
      font-family: "DejaVu Sans", sans-serif;
      font-size: 7.5pt;
      color: #64748b;
    }}
    @top-right {{
      content: "{TAG} · Verze {VER}";
      font-family: "DejaVu Sans", sans-serif;
      font-size: 7.5pt;
      color: #64748b;
    }}
    @bottom-left {{
      content: "IČO {COMP['ico']} · centrála {COMP['branch']} · strop {BUDGET} USD / měsíc · interní realizační plán";
      font-family: "DejaVu Sans", sans-serif;
      font-size: 7.2pt;
      color: #64748b;
    }}
    @bottom-right {{
      content: "Strana " counter(page) " z " counter(pages);
      font-family: "DejaVu Sans", sans-serif;
      font-size: 7.5pt;
      font-weight: 700;
      color: #1e3a5f;
    }}
  }}
  @page :first {{
    margin-top: 11mm;
    @top-left {{ content: none; }}
    @top-right {{ content: none; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: "DejaVu Sans", sans-serif;
    font-size: 8.6pt;
    line-height: 1.42;
    color: #1e293b;
    margin: 0;
  }}
  .hero {{
    background: linear-gradient(135deg, #0f2744 0%, #1e3a5f 65%, #065f46 100%);
    color: #ffffff;
    border-radius: 10px;
    padding: 16px 20px 14px 20px;
    margin-bottom: 12px;
  }}
  .hero-eyebrow {{
    font-size: 7.5pt;
    letter-spacing: 0.9px;
    text-transform: uppercase;
    color: #93c5fd;
    font-weight: 700;
    margin-bottom: 5px;
  }}
  .hero h1 {{
    font-size: 16.5pt;
    line-height: 1.2;
    margin: 0 0 6px 0;
    color: #ffffff;
  }}
  .hero-sub {{
    font-size: 8.7pt;
    color: #e2e8f0;
    margin: 0 0 11px 0;
  }}
  .hero code {{
    background: rgba(255, 255, 255, 0.16);
    color: #ffffff;
    padding: 1px 4px;
    border-radius: 3px;
    font-size: 8pt;
  }}
  .kpi-row {{
    display: flex;
    gap: 8px;
  }}
  .kpi {{
    flex: 1;
    background: rgba(255, 255, 255, 0.11);
    border: 1px solid rgba(255, 255, 255, 0.2);
    border-radius: 7px;
    padding: 6px 9px;
  }}
  .kpi-val {{
    font-size: 11.5pt;
    font-weight: 700;
    color: #ffffff;
  }}
  .kpi-lbl {{
    font-size: 7.1pt;
    color: #cbd5e1;
    margin-top: 1px;
  }}
  blockquote {{
    margin: 8px 0 12px 0;
    padding: 9px 12px;
    background: #f8fafc;
    border-left: 3.5px solid #1e3a5f;
    border-radius: 0 6px 6px 0;
    font-size: 8.3pt;
  }}
  blockquote p {{ margin: 0 0 5px 0; }}
  blockquote p:last-child {{ margin-bottom: 0; }}
  blockquote ul, blockquote ol {{ margin: 4px 0 4px 16px; padding: 0; }}
  h2 {{
    font-size: 12pt;
    color: #0f2744;
    border-bottom: 2px solid #0f2744;
    padding-bottom: 3px;
    margin: 15px 0 8px 0;
    break-after: avoid;
  }}
  h3 {{
    font-size: 10pt;
    color: #ffffff;
    background: #1e3a5f;
    padding: 5px 10px;
    border-radius: 5px;
    margin: 13px 0 7px 0;
    break-after: avoid;
  }}
  h3 code {{
    background: rgba(255, 255, 255, 0.18);
    color: #ffffff;
  }}
  p {{ margin: 0 0 6px 0; }}
  ul, ol {{ margin: 3px 0 7px 17px; padding: 0; }}
  li {{ margin-bottom: 2.5px; }}
  code {{
    font-family: "DejaVu Sans Mono", monospace;
    font-size: 7.7pt;
    background: #eef2f7;
    color: #0f2744;
    padding: 0.5px 3.5px;
    border-radius: 3px;
  }}
  hr {{
    border: none;
    border-top: 1px solid #cbd5e1;
    margin: 10px 0;
  }}
  .svg-wrap {{
    margin: 8px 0 12px 0;
    padding: 6px;
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 7px;
    break-inside: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 6px 0 11px 0;
    font-size: 7.7pt;
    line-height: 1.33;
  }}
  thead {{ display: table-header-group; }}
  tr {{ break-inside: avoid; }}
  th {{
    background: #0f2744;
    color: #ffffff;
    text-align: left;
    padding: 5px 6px;
    font-weight: 700;
    border: 1px solid #0f2744;
  }}
  th code {{
    background: rgba(255, 255, 255, 0.18);
    color: #ffffff;
  }}
  .wave-head {{
    break-inside: avoid;
    break-after: avoid;
  }}
  td {{
    padding: 4.5px 6px;
    border: 1px solid #cbd5e1;
    vertical-align: top;
  }}
  tbody tr:nth-child(even) td {{ background: #f8fafc; }}
  .step-card {{
    border: 1px solid #cbd5e1;
    border-left: 4px solid #059669;
    border-radius: 6px;
    padding: 7px 10px 6px 10px;
    margin: 0 0 8px 0;
    background: #ffffff;
    break-inside: avoid;
  }}
  .step-card h4 {{
    font-size: 9.2pt;
    color: #065f46;
    margin: 0 0 4px 0;
    padding-bottom: 3px;
    border-bottom: 1px solid #e2e8f0;
  }}
  .step-card h4 code {{
    background: #ecfdf5;
    color: #065f46;
    border: 1px solid #a7f3d0;
    padding: 0.5px 4px;
    font-size: 7.9pt;
  }}
  .step-card h4 code:first-child {{
    background: #065f46;
    color: #ffffff;
    border: none;
    padding: 1px 5.5px;
    font-size: 8pt;
  }}
  .step-card ul, .step-card ol {{
    margin: 2px 0 3px 16px;
  }}
  .step-card li {{
    margin-bottom: 2px;
  }}
</style>
</head>
<body>
  <div class="hero">
    <div class="hero-eyebrow">{COMP['name']} · {TAG} · IČO {COMP['ico']} · CENTRÁLA {COMP['branch']}</div>
    <h1>Master plán rozvoje ERP, informačního systému a hlasové komunikace</h1>
    <div class="hero-sub">
      Sjednocený realizační harmonogram krok za krokem (<code>M-00</code> až <code>M-24</code>) spojující výzkum hlasové <code>ai</code> komunikace (<code>gemini-4-live</code>, <code>Parakeet</code>, <code>Asterisk</code>, <code>Moodle</code>) s architektonickou a kódovou inspirací ERP Draivix — bez nákupu SaaS.
    </div>
    <div class="kpi-row">
      <div class="kpi">
        <div class="kpi-val">25 kroků</div>
        <div class="kpi-lbl">M-00 až M-24 ve 4 vlnách</div>
      </div>
      <div class="kpi">
        <div class="kpi-val">0 Kč licence</div>
        <div class="kpi-lbl">100 % suverénní open-source</div>
      </div>
      <div class="kpi">
        <div class="kpi-val">20–75 USD / m</div>
        <div class="kpi-lbl">Nový provoz uvnitř {BUDGET} USD</div>
      </div>
      <div class="kpi">
        <div class="kpi-val">100 % Decisions</div>
        <div class="kpi-lbl">Serverová brána + ZDR EU</div>
      </div>
    </div>
  </div>
  {body_html}
</body>
</html>
"""


def main() -> None:
    md_text = SRC_MD.read_text(encoding="utf-8")
    html = build_html(render_body(md_text))
    doc = weasyprint.HTML(string=html, base_url=str(ROOT)).render()
    doc.write_pdf(str(OUT_PDF))
    print(f"PDF_OK: {OUT_PDF} ({OUT_PDF.stat().st_size:,} bytes, {len(doc.pages)} pages)")


if __name__ == "__main__":
    main()
