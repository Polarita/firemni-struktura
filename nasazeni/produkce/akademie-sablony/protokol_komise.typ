// Protokol o zkoušce odborné způsobilosti před tříčlennou komisí
// Elektro Akademie Polarita · Polarita s.r.o.

#let load-data() = {
  if "data_file" in sys.inputs {
    json(sys.inputs.data_file)
  } else if "data" in sys.inputs {
    let raw = str(sys.inputs.data).trim()
    if raw.starts-with("{") {
      json(bytes(raw))
    } else {
      json(raw)
    }
  } else {
    panic("Chybí vstupní data (sys.inputs.data nebo sys.inputs.data_file).")
  }
}

#let d = load-data()

#let fmt-date(v) = {
  if v == none { return "—" }
  let s = str(v).trim()
  if s == "" { return "—" }
  let date-part = s.split("T").at(0)
  let parts = date-part.split("-")
  if parts.len() == 3 and parts.at(0).len() == 4 {
    parts.at(2) + ". " + parts.at(1) + ". " + parts.at(0)
  } else {
    s
  }
}

#let val-or(key, fallback) = {
  let v = d.at(key, default: none)
  if v == none or str(v).trim() == "" { fallback } else { str(v) }
}

#let is-yes(v) = {
  if v == true { true }
  else if v == false or v == none { false }
  else {
    let s = upper(str(v).trim())
    s in ("ANO", "YES", "TRUE", "1", "SPLNĚNO", "VYHOVĚL")
  }
}

#let check-cells(flag) = {
  let ok = is-yes(flag)
  (
    if ok { text(weight: "bold", fill: rgb("#1b5e3b"))[\[X\] ANO] } else { text(fill: rgb("#64748b"))[\[ \] ANO] },
    if not ok { text(weight: "bold", fill: rgb("#902425"))[\[X\] NE] } else { text(fill: rgb("#64748b"))[\[ \] NE] },
  )
}

#let druh = val-or("druh", "elektrotechnik")
#let druh-nazev = val-or(
  "druh_nazev",
  if druh == "vedouci" { "Vedoucí elektrotechnik (E2A)" } else { "Elektrotechnik (E2A)" },
)
#let rozsah-napeti = val-or("rozsah_napeti", "do 1000 V AC / 1500 V DC v objektech třídy A")
#let cislo-protokolu = val-or("cislo_protokolu", val-or("cislo_osvedceni", "—"))
#let cislo-osvedceni = val-or("cislo_osvedceni", "—")
#let spis = val-or("spis", "—")
#let provedeno = fmt-date(d.at("provedeno", default: none))
#let platnost-raw = d.at("platnost_do", default: none)
#let platnost-do = fmt-date(platnost-raw)
#let misto-zkousky = val-or("misto_zkousky", "Praha · Elektro Akademie Polarita")

#let jmeno = val-or("jmeno", "")
#let prijmeni = val-or("prijmeni", "")
#let titul-pred = val-or("titul_pred", "")
#let titul-za = val-or("titul_za", "")
#let cele-jmeno = (
  (titul-pred, jmeno, prijmeni).filter(p => p != "").join(" ")
    + if titul-za != "" { ", " + titul-za } else { "" }
)
#let datum-narozeni = d.at("datum_narozeni", default: none)
#let ucastnik-kod = val-or("ucastnik_kod", "—")

#let predseda = val-or("predseda", "Václav Šercl (1001)")
#let clen-1 = val-or("clen_1", "—")
#let clen-2 = val-or("clen_2", "—")

#let kurz = val-or("kurz", "Elektro Akademie Polarita — Zkouška odborné způsobilosti")
#let skore-raw = d.at("skore_pct", default: none)
#let body-dosazene = d.at("pisemna_body_dosazene", default: none)
#let body-max = d.at("pisemna_body_max", default: none)
#let spravne-odpovedi = d.at("spravne_odpovedi", default: none)
#let celkem-otazek = d.at("celkem_otazek", default: none)
#let arch-vahy = d.at("arch_vahy", default: none)
#let arch-verze = val-or("arch_verze", "")
#let arch-varianta = val-or("arch_varianta", "")
#let arch-manifest-sha = val-or("arch_manifest_sha256", val-or("manifest_sha256", ""))

// Deterministická pojistka přímo v šabloně proti obcházení validátoru:
// 1) Protokol komise nikdy nepřijme samotné procento bez doložených počtů bodů / odpovědí.
#let _ = if body-dosazene == none or body-max == none {
  panic("Protokol komise vyžaduje doložené počty ze zkušebního archu (pisemna_body_dosazene / pisemna_body_max); samotné procento nelze přijmout.")
}
#let _body-d-f = float(body-dosazene)
#let _body-m-f = float(body-max)
#let _ = if _body-m-f <= 0 or _body-d-f < 0 or _body-d-f > _body-m-f {
  panic("Neplatný rozsah dosažených bodů v protokolu komise.")
}
#let _computed-pct = (_body-d-f / _body-m-f) * 100.0
#let _ = if skore-raw != none and calc.abs(float(skore-raw) - _computed-pct) > 0.05 {
  panic("Rozporné procento skore_pct vůči dosaženým bodům ze zkušebního archu.")
}
#let _is-weighted-arch = if type(arch-vahy) == array and arch-vahy.len() > 0 {
  let _w-sum = arch-vahy.map(w => float(w)).sum()
  let _ = if calc.abs(_w-sum - _body-m-f) > 0.001 {
    panic("Maximum bodů neodpovídá součtu vah konkrétního zkušebního archu.")
  }
  let _ = if celkem-otazek != none and int(celkem-otazek) != arch-vahy.len() {
    panic("Počet otázek neodpovídá zkušebnímu archu.")
  }
  let _all-unit = arch-vahy.all(w => calc.abs(float(w) - 1.0) <= 0.0001)
  not _all-unit
} else {
  false
}
#let _ = if spravne-odpovedi != none and celkem-otazek != none {
  let _spr-i = int(spravne-odpovedi)
  let _cel-i = int(celkem-otazek)
  let _ = if _cel-i <= 0 or _spr-i < 0 or _spr-i > _cel-i {
    panic("Neplatný rozsah správných odpovědí v protokolu komise.")
  }
  if not _is-weighted-arch {
    if calc.abs(_body-d-f - float(_spr-i)) > 0.0001 or calc.abs(_body-m-f - float(_cel-i)) > 0.0001 {
      panic("Rozporný výsledek jednobodového archu: body neodpovídají počtu správných odpovědí.")
    }
  } else {
    let _sorted-w = arch-vahy.map(w => float(w)).sorted()
    let _min-w = if _spr-i > 0 { _sorted-w.slice(0, _spr-i).sum() } else { 0.0 }
    let _max-w = if _spr-i > 0 { _sorted-w.slice(_sorted-w.len() - _spr-i).sum() } else { 0.0 }
    if _body-d-f < _min-w - 0.0001 or _body-d-f > _max-w + 0.0001 {
      panic("Rozporný výsledek váženého archu: dosažené body nejsou dosažitelné z vah archu.")
    }
  }
} else if not _is-weighted-arch {
  let _ = if calc.abs(_body-d-f - calc.round(_body-d-f)) > 0.0001 or calc.abs(_body-m-f - calc.round(_body-m-f)) > 0.0001 {
    panic("Jednobodový arch vyžaduje celočíselné body a počty otázek.")
  }
}

#let skore-pct = if skore-raw != none { str(skore-raw) } else { str(calc.round(_computed-pct, digits: 2)) }
#let body-str = str(body-dosazene) + " / " + str(body-max) + " b."
#let pocet-str = if spravne-odpovedi != none and celkem-otazek != none {
  str(spravne-odpovedi) + " / " + str(celkem-otazek)
} else if not _is-weighted-arch {
  str(int(calc.round(_body-d-f))) + " / " + str(int(calc.round(_body-m-f)))
} else {
  "—"
}
#let pisemna-detail-label = if _is-weighted-arch {
  "Dosažené body (vážený arch)"
} else {
  "Počet správných odpovědí / bodů (jednobodový arch)"
}
#let pisemna-detail-val = if _is-weighted-arch and pocet-str != "—" {
  body-str + " (" + pocet-str + " otázek)"
} else if _is-weighted-arch {
  body-str
} else {
  pocet-str + " (" + body-str + ")"
}
#let arch-info-parts = (
  if _is-weighted-arch { "Vážený arch" } else { "Jednobodový arch (1 b./otázka)" },
  if arch-varianta != "" { "varianta " + arch-varianta } else { "" },
  if arch-verze != "" { "verze " + arch-verze } else { "" },
  if arch-manifest-sha != "" { "manifest " + arch-manifest-sha.slice(0, calc.min(12, arch-manifest-sha.len())) } else { "" },
).filter(p => p != "")
#let arch-info-str = arch-info-parts.join(" · ")

#let ustni-okruhy = d.at("ustni_okruhy", default: (
  "Právní předpisy a organizace bezpečné práce na elektrických zařízeních",
  "Ochrana před úrazem elektrickým proudem a zajištění pracoviště",
  "Technická opatření, měření a poskytování první pomoci při úrazu elektřinou",
))
#let ustni-hodnoceni = val-or("ustni_hodnoceni", val-or("ustni_vysledek", "Prokázal požadované znalosti a bezpečné pracovní postupy."))
#let celkovy-vyrok = upper(val-or("celkovy_vyrok", "PROSPĚL"))
#let uspel = celkovy-vyrok == "PROSPĚL"
#let _ = if uspel and _computed-pct < 80.0 {
  panic("Nelze vystavit kladný protokol komise (PROSPĚL) při písemném výsledku pod 80 %.")
}

#let overeni-kod = val-or("overeni_kod", "—")
#let overeni-url = val-or("overeni_url", "")
#let qr-svg = d.at("qr_svg", default: none)
#let qr-svg-path = d.at("qr_svg_path", default: none)

#let navy = rgb("#1b3b5a")
#let slate = rgb("#475569")
#let border = rgb("#cbd5e1")
#let surface = rgb("#f8fafc")
#let pass-color = rgb("#1b5e3b")
#let fail-color = rgb("#902425")

#set document(
  title: "Protokol o zkoušce odborné způsobilosti · " + cislo-protokolu,
  author: "Polarita s.r.o.",
)
#set page(
  paper: "a4",
  margin: (top: 14mm, bottom: 15mm, left: 15mm, right: 15mm),
  footer: context [
    #line(length: 100%, stroke: 0.5pt + border)
    #v(1.5mm)
    #text(size: 7.5pt, fill: slate)[
      Polarita s.r.o. · IČO 14180324 · Protokol #cislo-protokolu · Spis #spis
      #h(1fr)
      Strana #counter(page).display("1 / 1", both: true)
    ]
  ],
)
#set text(lang: "cs", size: 9pt, fill: rgb("#0f172a"))

#box(
  width: 100%,
  stroke: (top: 3pt + navy, bottom: 0.8pt + border, left: 0.8pt + border, right: 0.8pt + border),
  inset: (x: 4.5mm, y: 3.5mm),
  fill: surface,
)[
  #grid(
    columns: (1.45fr, 1fr),
    gutter: 5mm,
    [
      #text(size: 12pt, weight: "bold", fill: navy)[Polarita s.r.o.] #h(2mm) #text(size: 9pt, weight: "bold", fill: rgb("#23546a"))[· Elektro Akademie Polarita] \
      #text(size: 7.8pt, fill: slate)[
        Sídlo: Na Folimance 2155/15, Vinohrady, 120 00 Praha 2, Česká republika \
        IČO: 14180324 · DIČ: CZ14180324 · MS v Praze, sp. zn. C 361683 · ISDS: w9bbdva
      ]
    ],
    [
      #align(right)[
        #text(size: 7.5pt, fill: slate)[ČÍSLO PROTOKOLU] \
        #text(font: "DejaVu Sans Mono", size: 10pt, weight: "bold", fill: navy)[#cislo-protokolu] \
        #text(size: 7.5pt, fill: slate)[Spis: ] #text(font: "DejaVu Sans Mono", size: 8.5pt, weight: "bold")[#spis]
        #if cislo-osvedceni != "—" [
          \ #text(size: 7.5pt, fill: slate)[Osvědčení: ] #text(font: "DejaVu Sans Mono", size: 8.5pt, weight: "bold")[#cislo-osvedceni]
        ]
      ]
    ],
  )
]

#v(4mm)

#align(center)[
  #text(size: 14pt, weight: "bold", fill: navy)[
    PROTOKOL O ZKOUŠCE ODBORNÉ ZPŮSOBILOSTI PŘED KOMISÍ
  ] \
  #text(size: 8.5pt, fill: slate)[
    Záznam o ověření předpokladů, průběhu písemné i ústní zkoušky a výroku tříčlenné zkušební komise
  ]
]

#v(3.5mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[1. Základní údaje a tříčlenná zkušební komise]
#v(1mm)
#table(
  columns: (42mm, 1fr, 38mm, 1fr),
  inset: (x: 3mm, y: 2.2mm),
  stroke: 0.5pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Datum zkoušky*], [#provedeno], [*Místo konání*], [#misto-zkousky],
  [*Stupeň způsobilosti*], [#text(weight: "bold", fill: navy)[#druh-nazev]], [*Rozsah napětí*], [#rozsah-napeti],
)

#v(2mm)

#table(
  columns: (42mm, 1fr, 38mm),
  inset: (x: 3mm, y: 2mm),
  stroke: 0.5pt + border,
  fill: (_, y) => if y == 0 { rgb("#e2e8f0") } else { white },
  table.header([*Funkce v komisi*], [*Jméno, příjmení / identifikátor*], [*Role*]),
  [Předseda komise], [#text(weight: "bold")[#predseda]], [Řízení zkoušky (QES)],
  [Člen komise 1], [#clen-1], [Odborné hodnocení],
  [Člen komise 2], [#clen-2], [Odborné hodnocení],
)

#v(3mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[2. Identifikace uchazeče]
#v(1mm)
#table(
  columns: (42mm, 1fr, 38mm, 1fr),
  inset: (x: 3mm, y: 2.2mm),
  stroke: 0.5pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Uchazeč*], [#text(weight: "bold")[#cele-jmeno]], [*Evidenční kód*], [#text(font: "DejaVu Sans Mono", weight: "bold")[#ucastnik-kod]],
  [*Datum narození*], [#fmt-date(datum-narozeni)], [*Předání údajů*], [Compliance Bridge],
)

#v(3mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[3. Ověření zákonných předpokladů uchazeče]
#v(1mm)
#let (vz-ano, vz-ne) = check-cells(d.at("predpoklad_vzdelani", default: false))
#let (pr-ano, pr-ne) = check-cells(d.at("predpoklad_praxe", default: false))
#let (zd-ano, zd-ne) = check-cells(d.at("predpoklad_zdravotni", default: false))
#table(
  columns: (1fr, 22mm, 22mm, 52mm),
  inset: (x: 3mm, y: 2mm),
  stroke: 0.5pt + border,
  align: (left, center, center, left),
  fill: (_, y) => if y == 0 { rgb("#e2e8f0") } else { white },
  table.header([*Zákonný předpoklad*], [*ANO*], [*NE*], [*Poznámka / doložení*]),
  [1. Odborné elektrotechnické vzdělání], [#vz-ano], [#vz-ne], [#val-or("doklad_vzdelani", "Ověřeno dle předloženého dokladu")],
  [2. Odborná praxe v požadovaném rozsahu], [#pr-ano], [#pr-ne], [#val-or("delka_praxe", "Ověřeno dle potvrzení o praxi")],
  [3. Zdravotní způsobilost k výkonu činnosti], [#zd-ano], [#zd-ne], [#val-or("lekar_posudek", "Platný lékařský posudek")],
)

#v(3mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[4. Výsledek písemného testu (Moodle)]
#v(1mm)
#table(
  columns: (42mm, 1fr, 44mm, 1fr),
  inset: (x: 3mm, y: 2.2mm),
  stroke: 0.5pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Kurz / zkušební test*], table.cell(colspan: 3)[#kurz],
  [*Zkušební arch a váhy*], table.cell(colspan: 3)[#arch-info-str],
  [*Procentní výsledek*], [#text(weight: "bold")[#skore-pct %]], [*#pisemna-detail-label*], [#pisemna-detail-val],
)

#v(3mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[5. Záznam z ústní části zkoušky]
#v(1mm)
#block(
  width: 100%,
  stroke: 0.5pt + border,
  inset: 3mm,
  fill: white,
)[
  *Prozkoušené tematické okruhy:*
  #v(1mm)
  #for item in ustni-okruhy [
    #if type(item) == dictionary [
      - *#item.at("okruh", default: "")*: #item.at("hodnoceni", default: "Vyhověl")
    ] else [
      - #str(item)
    ]
  ]
  #v(1.5mm)
  *Hodnocení ústní části komisí:* #ustni-hodnoceni
]

#v(3mm)

#block(
  width: 100%,
  stroke: 1.2pt + if uspel { pass-color } else { fail-color },
  radius: 2pt,
  inset: (x: 4mm, y: 3mm),
  fill: if uspel { rgb("#f0fdf4") } else { rgb("#fef2f2") },
)[
  #grid(
    columns: (1fr, auto),
    align: (left + horizon, right + horizon),
    [
      #text(size: 8.5pt, weight: "bold", fill: slate)[6. CELKOVÝ VÝROK ZKUŠEBNÍ KOMISE] \
      #text(size: 14pt, weight: "bold", fill: if uspel { pass-color } else { fail-color })[
        #celkovy-vyrok
      ]
    ],
    [
      #align(right)[
        #if uspel [
          #text(size: 8pt, fill: slate)[Platnost osvědčení (+3 roky):] \
          #text(size: 11pt, weight: "bold", fill: pass-color)[do #platnost-do]
        ] else [
          #text(size: 8pt, fill: fail-color)[Osvědčení o odborné způsobilosti \ se na základě výsledku nevydává.]
        ]
      ]
    ],
  )
]

#v(3.5mm)

#text(size: 9.5pt, weight: "bold", fill: navy)[7. Podpisy členů komise a ověření protokolu]
#v(1.5mm)
#grid(
  columns: (1fr, 1fr, 1fr),
  gutter: 3mm,
  ..((
    ("Předseda komise (QES)", predseda, "Kvalifikovaný elektronický podpis"),
    ("Člen komise 1", clen-1, "Vlastnoruční / el. podpis"),
    ("Člen komise 2", clen-2, "Vlastnoruční / el. podpis"),
  ).map(((role, osoba, note)) => box(
    width: 100%,
    height: 24mm,
    stroke: 0.5pt + border,
    inset: 2.5mm,
    fill: white,
  )[
    #text(size: 7.5pt, weight: "bold", fill: navy)[#role] \
    #text(size: 8pt, weight: "bold")[#osoba]
    #v(1fr)
    #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.5pt))
    #text(size: 6.8pt, fill: slate)[#note]
  ]))
)

#v(2.5mm)

#box(
  width: 100%,
  stroke: 0.5pt + border,
  inset: 2.5mm,
  fill: surface,
)[
  #grid(
    columns: (18mm, 1fr),
    gutter: 3mm,
    align: (center + horizon, left + horizon),
    [
      #if qr-svg != none and str(qr-svg).trim() != "" [
        #image(bytes(str(qr-svg)), format: "svg", width: 17mm)
      ] else if qr-svg-path != none and str(qr-svg-path).trim() != "" [
        #image(str(qr-svg-path), format: "svg", width: 17mm)
      ] else [
        #box(width: 17mm, height: 17mm, stroke: 0.6pt + slate, fill: white)[
          #align(center + horizon)[#text(size: 6pt, fill: slate)[QR]]
        ]
      ]
    ],
    [
      #text(size: 7.5pt, fill: slate)[Ověřovací kód protokolu: ]
      #text(font: "DejaVu Sans Mono", size: 8pt, weight: "bold", fill: navy)[#overeni-kod] \
      #if overeni-url != "" [
        #text(size: 7pt, fill: slate)[Ověřovací adresa: ]
        #text(font: "DejaVu Sans Mono", size: 7pt, fill: navy)[#link(overeni-url)[#overeni-url]]
      ]
    ],
  )
]
