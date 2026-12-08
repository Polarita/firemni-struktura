// Zápis o školení a přezkoušení osoby poučené (bez tříčlenné komise)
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

#let cislo-zapisu = val-or("cislo_zapisu", val-or("cislo_osvedceni", "—"))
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
#let pracovni-zarazeni = val-or("pracovni_zarazeni", "Pracovník seznámený a poučený pro obsluhu jednoduchých EZ")
#let provedeno = fmt-date(d.at("provedeno", default: none))
#let platnost-do = fmt-date(d.at("platnost_do", default: none))
#let misto-zkousky = val-or("misto_zkousky", "Praha · Elektro Akademie Polarita")

#let kurz = val-or("kurz", "Elektro Akademie Polarita — Osoba poučená")
#let skore-pct = val-or("skore_pct", "—")
#let spravne-odpovedi = d.at("spravne_odpovedi", default: none)
#let celkem-otazek = d.at("celkem_otazek", default: none)
#let pocet-str = if spravne-odpovedi != none and celkem-otazek != none {
  str(spravne-odpovedi) + " / " + str(celkem-otazek)
} else if spravne-odpovedi != none {
  str(spravne-odpovedi)
} else {
  "—"
}
#let vysledek = upper(val-or("celkovy_vyrok", val-or("vysledek", "PROSPĚL")))
#let uspel = vysledek == "PROSPĚL"

#let rozsah-pouceni = d.at("rozsah_pouceni", default: (
  "Bezpečnost práce a zásady ochrany zdraví při práci v blízkosti elektrických zařízení.",
  "Ochrana před úrazem elektrickým proudem, význam krytí, izolace a zákaz zásahů do živých částí.",
  "Postup při mimořádné události, bezpečné odpojení a základy první pomoci při úrazu elektrickým proudem.",
  "Obsluha jednoduchých elektrických zařízení a spotřebičů nízkého napětí v rozsahu poučení.",
))

#let skolitel = val-or("skolitel", "Martin Pokorný · osoba znalá")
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
  title: "Zápis o školení a přezkoušení osoby poučené · " + cislo-zapisu,
  author: "Polarita s.r.o.",
)
#set page(
  paper: "a4",
  margin: (top: 15mm, bottom: 16mm, left: 16mm, right: 16mm),
  footer: context [
    #line(length: 100%, stroke: 0.5pt + border)
    #v(2mm)
    #text(size: 7.5pt, fill: slate)[
      Polarita s.r.o. · IČO 14180324 · Elektro Akademie Polarita · Zápis #cislo-zapisu · Spis #spis
      #h(1fr)
      Strana #counter(page).display("1 / 1", both: true)
    ]
  ],
)
#set text(lang: "cs", size: 9.5pt, fill: rgb("#0f172a"))

#box(
  width: 100%,
  stroke: (top: 3pt + navy, bottom: 0.8pt + border, left: 0.8pt + border, right: 0.8pt + border),
  inset: (x: 5mm, y: 4mm),
  fill: surface,
)[
  #grid(
    columns: (1.45fr, 1fr),
    gutter: 5mm,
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
        #text(size: 7.5pt, fill: slate)[ČÍSLO ZÁPISU] \
        #text(font: "DejaVu Sans Mono", size: 10.5pt, weight: "bold", fill: navy)[#cislo-zapisu] \
        #v(1mm)
        #text(size: 7.5pt, fill: slate)[ČÍSLO SPISU] \
        #text(font: "DejaVu Sans Mono", size: 9pt, weight: "bold")[#spis]
      ]
    ],
  )
]

#v(5mm)

#align(center)[
  #text(size: 15pt, weight: "bold", fill: navy)[
    ZÁPIS O ŠKOLENÍ A PŘEZKOUŠENÍ OSOBY POUČENÉ
  ] \
  #text(size: 8.5pt, fill: slate)[
    Doklad o seznámení, odborném poučení a ověření znalostí pro činnost a obsluhu elektrických zařízení v rozsahu osoby poučené
  ]
]

#v(4mm)

#text(size: 10pt, weight: "bold", fill: navy)[1. Účastník školení (poučená osoba)]
#v(1.5mm)
#table(
  columns: (44mm, 1fr, 40mm, 1fr),
  inset: (x: 3.5mm, y: 2.5mm),
  stroke: 0.6pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Jméno a příjmení*], [#text(weight: "bold")[#cele-jmeno]], [*Evidenční kód*], [#text(font: "DejaVu Sans Mono", weight: "bold")[#ucastnik-kod]],
  [*Datum narození*], [#fmt-date(datum-narozeni)], [*Datum školení*], [#provedeno],
  [*Zařazení / činnost*], table.cell(colspan: 3)[#pracovni-zarazeni],
  [*Místo školení*], [#misto-zkousky], [*Platnost poučení do*], [#text(weight: "bold", fill: pass-color)[#platnost-do]],
)

#v(4mm)

#text(size: 10pt, weight: "bold", fill: navy)[2. Rozsah provedeného poučení]
#v(1.5mm)
#block(
  width: 100%,
  stroke: 0.6pt + border,
  inset: 3.5mm,
  fill: white,
)[
  Účastník byl v rámci školení prokazatelně seznámen s předpisy pro bezpečné zacházení s elektrickými zařízeními v tomto rozsahu:
  #v(1.5mm)
  #for bod in rozsah-pouceni [
    - #str(bod)
  ]
  #v(1.5mm)
  #text(size: 8.5pt, fill: slate)[
    Poučená osoba nesmí samostatně provádět montáž, opravy ani jiné práce na živých částech elektrických zařízení vyhrazených osobám s vyšší elektrotechnickou kvalifikací.
  ]
]

#v(4mm)

#text(size: 10pt, weight: "bold", fill: navy)[3. Výsledek online přezkoušení]
#v(1.5mm)
#table(
  columns: (44mm, 1fr, 42mm, 1fr),
  inset: (x: 3.5mm, y: 2.5mm),
  stroke: 0.6pt + border,
  fill: (x, _) => if x == 0 or x == 2 { surface } else { white },
  [*Kurz (Moodle)*], table.cell(colspan: 3)[#kurz],
  [*Výsledek testu*], [#text(weight: "bold")[#skore-pct %] #if pocet-str != "—" [ (#pocet-str)]],
  [*Celkové hodnocení*], [#text(weight: "bold", fill: if uspel { pass-color } else { fail-color })[#vysledek]],
)

#v(4.5mm)

#text(size: 10pt, weight: "bold", fill: navy)[4. Podpisy a potvrzení poučení]
#v(1.5mm)
#grid(
  columns: (1fr, 1fr),
  gutter: 5mm,
  [
    #block(
      width: 100%,
      height: 30mm,
      stroke: 0.6pt + border,
      inset: 3.5mm,
      fill: white,
    )[
      #text(size: 8.5pt, weight: "bold", fill: navy)[Osoba znalá (školitel)] \
      #text(size: 9pt, weight: "bold")[#skolitel] \
      #text(size: 7.8pt, fill: slate)[Potvrzuji provedení poučení a přezkoušení účastníka.]
      #v(1fr)
      #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.6pt))
      #text(size: 7.2pt, fill: slate)[Podpis školitele · dne #provedeno]
    ]
  ],
  [
    #block(
      width: 100%,
      height: 30mm,
      stroke: 0.6pt + border,
      inset: 3.5mm,
      fill: white,
    )[
      #text(size: 8.5pt, weight: "bold", fill: navy)[Poučený pracovník] \
      #text(size: 9pt, weight: "bold")[#cele-jmeno] \
      #text(size: 7.8pt, fill: slate)[Potvrzuji absolvování školení a porozumění rozsahu poučení.]
      #v(1fr)
      #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.6pt))
      #text(size: 7.2pt, fill: slate)[Podpis poučeného pracovníka · dne #provedeno]
    ]
  ],
)

#v(4mm)

#box(
  width: 100%,
  stroke: 0.6pt + border,
  inset: 3mm,
  fill: surface,
)[
  #grid(
    columns: (22mm, 1fr),
    gutter: 3.5mm,
    align: (center + horizon, left + horizon),
    [
      #if qr-svg != none and str(qr-svg).trim() != "" [
        #image(bytes(str(qr-svg)), format: "svg", width: 20mm)
      ] else if qr-svg-path != none and str(qr-svg-path).trim() != "" [
        #image(str(qr-svg-path), format: "svg", width: 20mm)
      ] else [
        #box(width: 20mm, height: 20mm, stroke: 0.6pt + slate, fill: white)[
          #align(center + horizon)[#text(size: 6.5pt, fill: slate)[QR OVĚŘENÍ]]
        ]
      ]
    ],
    [
      #text(size: 8pt, weight: "bold", fill: navy)[Ověření zápisu] \
      #text(size: 7.8pt, fill: slate)[Ověřovací kód: ]
      #text(font: "DejaVu Sans Mono", size: 8.5pt, weight: "bold")[#overeni-kod] \
      #if overeni-url != "" [
        #text(size: 7.5pt, fill: slate)[Ověřovací URL: ]
        #text(font: "DejaVu Sans Mono", size: 7pt, fill: navy)[#link(overeni-url)[#overeni-url]]
      ]
    ],
  )
]
