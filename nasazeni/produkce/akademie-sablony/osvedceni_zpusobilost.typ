// Osvědčení o odborné způsobilosti v elektrotechnice (elektrotechnik / vedoucí elektrotechnik)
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

#let druh = val-or("druh", "elektrotechnik")
#let druh-nazev = val-or(
  "druh_nazev",
  if druh == "vedouci" { "Vedoucí elektrotechnik (E2A)" } else { "Elektrotechnik (E2A)" },
)
#let rozsah-napeti = val-or("rozsah_napeti", "do 1000 V AC / 1500 V DC v objektech třídy A")
#let rozsah-cinnosti = val-or(
  "rozsah_cinnosti",
  if druh == "vedouci" {
    "Samostatné provádění prací na elektrických zařízeních, řízení činnosti na elektrických zařízeních, řízení provozu a organizace prací v rozsahu udělené kvalifikace."
  } else {
    "Samostatné provádění montáží, oprav, údržby, prohlídek a obsluhy elektrických zařízení v rozsahu udělené kvalifikace."
  },
)

#let cislo-osvedceni = val-or("cislo_osvedceni", "—")
#let spis = val-or("spis", "—")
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
#let provedeno = fmt-date(d.at("provedeno", default: none))
#let platnost-do = fmt-date(d.at("platnost_do", default: none))
#let misto-zkousky = val-or("misto_zkousky", "Praha · Elektro Akademie Polarita")
#let skore-pct = val-or("skore_pct", "—")
#let ustni-vysledek = val-or("ustni_vysledek", "Prospěl")
#let predseda = val-or("predseda", "Václav Šercl (1001)")
#let clen-1 = val-or("clen_1", "—")
#let clen-2 = val-or("clen_2", "—")
#let overeni-kod = val-or("overeni_kod", "—")
#let overeni-url = val-or("overeni_url", "")
#let qr-svg = d.at("qr_svg", default: none)
#let qr-svg-path = d.at("qr_svg_path", default: none)

#let navy = rgb("#1b3b5a")
#let slate = rgb("#475569")
#let border = rgb("#cbd5e1")
#let surface = rgb("#f8fafc")
#let accent-bg = rgb("#eef4f8")

#set document(
  title: "Osvědčení o odborné způsobilosti · " + cislo-osvedceni,
  author: "Polarita s.r.o.",
)
#set page(
  paper: "a4",
  margin: (top: 15mm, bottom: 16mm, left: 16mm, right: 16mm),
  footer: context [
    #line(length: 100%, stroke: 0.5pt + border)
    #v(2mm)
    #text(size: 7.5pt, fill: slate)[
      Polarita s.r.o. · IČO 14180324 · Elektro Akademie Polarita · Osvědčení #cislo-osvedceni · Spis #spis
      #h(1fr)
      Strana #counter(page).display("1 / 1", both: true)
    ]
  ],
)
#set text(lang: "cs", size: 9.5pt, fill: rgb("#0f172a"))

#box(
  width: 100%,
  stroke: (top: 3pt + navy, bottom: 0.8pt + border, left: 0.8pt + border, right: 0.8pt + border),
  inset: (x: 5mm, y: 4.5mm),
  fill: surface,
)[
  #grid(
    columns: (1.45fr, 1fr),
    gutter: 6mm,
    align: (left + top, right + top),
    [
      #text(size: 13pt, weight: "bold", fill: navy)[Polarita s.r.o.] \
      #text(size: 9pt, weight: "bold", fill: rgb("#23546a"))[Elektro Akademie Polarita] \
      #v(1mm)
      #text(size: 8pt, fill: slate)[
        Sídlo: Na Folimance 2155/15, Vinohrady, 120 00 Praha 2, Česká republika \
        IČO: 14180324 · DIČ: CZ14180324 · MS v Praze, sp. zn. C 361683 · ISDS: w9bbdva
      ]
    ],
    [
      #align(right)[
        #text(size: 7.5pt, fill: slate)[EVIDENČNÍ ČÍSLO DOKLADU] \
        #text(font: "DejaVu Sans Mono", size: 11pt, weight: "bold", fill: navy)[#cislo-osvedceni] \
        #v(1.2mm)
        #text(size: 7.5pt, fill: slate)[ČÍSLO SPISU] \
        #text(font: "DejaVu Sans Mono", size: 9.5pt, weight: "bold")[#spis]
      ]
    ],
  )
]

#v(6mm)

#align(center)[
  #text(size: 8.5pt, tracking: 1.2pt, weight: "bold", fill: rgb("#23546a"))[
    ODBORNÁ ZPŮSOBILOST V ELEKTROTECHNICE
  ]
  #v(1.5mm)
  #text(size: 18pt, weight: "bold", fill: navy)[
    OSVĚDČENÍ O ODBORNÉ ZPŮSOBILOSTI
  ]
  #v(1.5mm)
  #text(size: 9pt, fill: slate)[
    vydané na základě úspěšného složení zkoušky odborné způsobilosti k výkonu činností na elektrických zařízeních před tříčlennou zkušební komisí
  ]
]

#v(5mm)

#block(
  width: 100%,
  stroke: 1pt + navy,
  radius: 3pt,
  inset: 5mm,
  fill: accent-bg,
)[
  #text(size: 8pt, weight: "bold", fill: slate)[DRŽITEL OSVĚDČENÍ]
  #v(1.5mm)
  #text(size: 15pt, weight: "bold", fill: rgb("#0f172a"))[#cele-jmeno]
  #v(2mm)
  #grid(
    columns: (1fr, 1fr),
    gutter: 4mm,
    [
      #text(size: 8pt, fill: slate)[Evidenční kód držitele:] \
      #text(font: "DejaVu Sans Mono", size: 9.5pt, weight: "bold")[#ucastnik-kod]
    ],
    [
      #if datum-narozeni != none and str(datum-narozeni).trim() != "" [
        #text(size: 8pt, fill: slate)[Datum narození:] \
        #text(size: 9.5pt, weight: "bold")[#fmt-date(datum-narozeni)]
      ] else [
        #text(size: 8pt, fill: slate)[Identifikace:] \
        #text(size: 9pt)[Ověřeno v evidenci Compliance Bridge]
      ]
    ],
  )
]

#v(4.5mm)

#text(size: 10pt, weight: "bold", fill: navy)[1. Rozsah odborné způsobilosti]
#v(1.5mm)
#table(
  columns: (48mm, 1fr),
  inset: (x: 3.5mm, y: 2.8mm),
  stroke: 0.6pt + border,
  fill: (x, _) => if x == 0 { surface } else { white },
  [*Stupeň způsobilosti*], [#text(size: 10.5pt, weight: "bold", fill: navy)[#druh-nazev]],
  [*Rozsah napětí a objektů*], [#rozsah-napeti],
  [*Oprávnění k činnosti*], [#rozsah-cinnosti],
)

#v(4mm)

#text(size: 10pt, weight: "bold", fill: navy)[2. Údaje o zkoušce a platnosti osvědčení]
#v(1.5mm)
#table(
  columns: (48mm, 1fr, 44mm, 1fr),
  inset: (x: 3.5mm, y: 2.6mm),
  stroke: 0.6pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Datum zkoušky*], [#provedeno], [*Platnost do*], [#text(weight: "bold", fill: rgb("#1b5e3b"))[#platnost-do]],
  [*Písemný test (Moodle)*], [#skore-pct %], [*Ústní část zkoušky*], [#ustni-vysledek],
  [*Místo konání zkoušky*], table.cell(colspan: 3)[#misto-zkousky],
)

#v(4mm)

#text(size: 10pt, weight: "bold", fill: navy)[3. Tříčlenná zkušební komise]
#v(1.5mm)
#table(
  columns: (48mm, 1fr),
  inset: (x: 3.5mm, y: 2.5mm),
  stroke: 0.6pt + border,
  fill: (x, _) => if x == 0 { surface } else { white },
  [*Předseda komise*], [#text(weight: "bold")[#predseda]],
  [*Člen komise*], [#clen-1],
  [*Člen komise*], [#clen-2],
)

#v(5mm)

#grid(
  columns: (1.25fr, 1fr),
  gutter: 5mm,
  [
    #block(
      width: 100%,
      height: 36mm,
      stroke: 0.7pt + border,
      radius: 2pt,
      inset: 4mm,
      fill: white,
    )[
      #text(size: 8.5pt, weight: "bold", fill: navy)[Kvalifikovaný elektronický podpis (QES)] \
      #text(size: 8pt, fill: slate)[Za Elektro Akademii Polarita a zkušební komisi:] \
      #v(1.5mm)
      #text(size: 9pt, weight: "bold")[#predseda] \
      #text(size: 8pt, fill: slate)[předseda zkušební komise]
      #v(1fr)
      #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.6pt))
      #v(1mm)
      #text(size: 7.5pt, fill: slate)[Vydáno dne #provedeno · opatřeno QES předsedy komise]
    ]
  ],
  [
    #block(
      width: 100%,
      height: 36mm,
      stroke: 0.7pt + border,
      radius: 2pt,
      inset: 3.5mm,
      fill: surface,
    )[
      #grid(
        columns: (25mm, 1fr),
        gutter: 3mm,
        align: (center + horizon, left + top),
        [
          #if qr-svg != none and str(qr-svg).trim() != "" [
            #image(bytes(str(qr-svg)), format: "svg", width: 24mm)
          ] else if qr-svg-path != none and str(qr-svg-path).trim() != "" [
            #image(str(qr-svg-path), format: "svg", width: 24mm)
          ] else [
            #box(width: 24mm, height: 24mm, stroke: 0.7pt + slate, inset: 1.5mm, radius: 2pt, fill: white)[
              #align(center + horizon)[
                #text(size: 6.5pt, fill: slate)[QR KÓD \ OVĚŘENÍ]
              ]
            ]
          ]
        ],
        [
          #text(size: 8pt, weight: "bold", fill: navy)[Ověření platnosti] \
          #v(1mm)
          #text(size: 7.5pt, fill: slate)[Ověřovací kód:] \
          #text(font: "DejaVu Sans Mono", size: 8pt, weight: "bold")[#overeni-kod] \
          #v(1.2mm)
          #if overeni-url != "" [
            #text(size: 6.8pt, fill: slate)[Ověření online:] \
            #text(font: "DejaVu Sans Mono", size: 6.2pt, fill: navy)[#link(overeni-url)[#overeni-url]]
          ]
        ],
      )
    ]
  ],
)
