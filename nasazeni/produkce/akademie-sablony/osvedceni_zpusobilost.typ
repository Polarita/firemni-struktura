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
#let provedeno-raw = d.at("provedeno", default: none)
#let provedeno = fmt-date(provedeno-raw)
#let explicit-vydani-raw = d.at("datum_prvniho_vydani", default: d.at("datum_vydani", default: none))
#let has-explicit-vydani = explicit-vydani-raw != none and str(explicit-vydani-raw).trim() != ""
#let datum-vydani-raw = if has-explicit-vydani { explicit-vydani-raw } else { provedeno-raw }
#let datum-vydani = fmt-date(datum-vydani-raw)
#let datum-dotisku-raw = d.at("datum_dotisku", default: none)
#let datum-dotisku = fmt-date(datum-dotisku-raw)
#let je-dotisk-flag = d.at("je_dotisk", default: false) == true
#let je-dotisk = je-dotisk-flag or (datum-dotisku-raw != none and str(datum-dotisku-raw).trim() != "")
#let platnost-raw = d.at("platnost_do", default: none)
#let platnost-do = fmt-date(platnost-raw)
#let podepsano-qes = d.at("podepsano_qes", default: false) == true
#let misto-zkousky = val-or("misto_zkousky", "Praha · Elektro Akademie Polarita")
#let skore-raw = d.at("skore_pct", default: none)
#let skore-pct = val-or("skore_pct", "—")
#let body-dosazene = d.at("pisemna_body_dosazene", default: none)
#let body-max = d.at("pisemna_body_max", default: none)
#let spravne-odpovedi = d.at("spravne_odpovedi", default: none)
#let celkem-otazek = d.at("celkem_otazek", default: none)
#let ustni-vysledek = val-or("ustni_vysledek", "Prospěl")
#let ustni-hodnoceni-raw = val-or("ustni_hodnoceni", "")
#let ustni-okruhy = d.at("ustni_okruhy", default: none)
#let ustni-vyh-raw = d.at("ustni_vyhovujici", default: d.at("ustni_spravne", default: none))
#let ustni-cel-raw = d.at("ustni_celkem", default: d.at("ustni_otazek", default: none))
#let ustni-skore-raw = d.at("ustni_skore_pct", default: none)
#let predseda = val-or("predseda", "Václav Šercl (1001)")
#let clen-1 = val-or("clen_1", "—")
#let clen-2 = val-or("clen_2", "—")

// Deterministické pojistky osvědčení (shodné s protokolem komise proti obcházení validátoru):
#let _invalid-members = ("", "none", "null", "nil", "n/a", "-", "—", "--")
#let _ = if lower(predseda.trim()) in _invalid-members or lower(clen-1.trim()) in _invalid-members or lower(clen-2.trim()) in _invalid-members {
  panic("Osvědčení vyžaduje všechny 3 platné členy zkušební komise (predseda, clen_1, clen_2).")
}
#let _ = if lower(predseda.trim()) == lower(clen-1.trim()) or lower(predseda.trim()) == lower(clen-2.trim()) or lower(clen-1.trim()) == lower(clen-2.trim()) {
  panic("Všichni 3 členové zkušební komise musí být odlišné osoby.")
}
#let _ = if celkem-otazek != none and int(celkem-otazek) < 10 {
  panic("Písemná část komisionální zkoušky musí obsahovat alespoň 10 otázek.")
}
#let _ = if spravne-odpovedi != none and celkem-otazek != none {
  let _so = int(spravne-odpovedi)
  let _co = int(celkem-otazek)
  if _co <= 0 or _so < 0 or _so > _co or (float(_so) / float(_co)) * 100.0 < 80.0 {
    panic("Nelze vystavit osvědčení při podílu správných odpovědí pod 80 %.")
  }
}
#let _ = if body-dosazene != none and body-max != none {
  let _bd = float(body-dosazene)
  let _bm = float(body-max)
  if _bm <= 0 or _bd < 0 or _bd > _bm or (_bd / _bm) * 100.0 < 80.0 {
    panic("Nelze vystavit osvědčení při písemném výsledku pod 80 %.")
  }
}
#let _ = if skore-raw != none and float(skore-raw) < 80.0 {
  panic("Nelze vystavit osvědčení při písemném skóre pod 80 %.")
}
#let _ = if je-dotisk and not has-explicit-vydani {
  panic("Dotisk osvědčení vyžaduje explicitně doložené datum prvního vydání (datum_prvniho_vydani / datum_vydani).")
}
#let _ = if je-dotisk-flag and (datum-dotisku-raw == none or str(datum-dotisku-raw).trim() == "") {
  panic("Při příznaku je_dotisk=true musí být vyplněno datum_dotisku.")
}
#let _add-three-years-iso(raw) = {
  if raw == none { return none }
  let s = str(raw).trim().split("T").at(0)
  let parts = s.split("-")
  if parts.len() != 3 or parts.at(0).len() != 4 { return none }
  let y = int(parts.at(0)) + 3
  let m = parts.at(1)
  let day = parts.at(2)
  let is-leap = (calc.rem(y, 4) == 0 and calc.rem(y, 100) != 0) or calc.rem(y, 400) == 0
  let adj-day = if m == "02" and day == "29" and not is-leap { "28" } else { day }
  str(y) + "-" + m + "-" + adj-day
}
#let _expected-platnost-iso = _add-three-years-iso(datum-vydani-raw)
#let _platnost-iso = if platnost-raw != none { str(platnost-raw).trim().split("T").at(0) } else { "" }
#let _ = if _expected-platnost-iso != none and _platnost-iso != "" and _platnost-iso != _expected-platnost-iso {
  panic("Neplatné datum platnost_do: musí být přesně +3 roky od data prvního vydání (" + _expected-platnost-iso + ").")
}
#let _oral-passed = 0
#let _oral-rated = 0
#if type(ustni-okruhy) == array {
  for _item in ustni-okruhy {
    if type(_item) == dictionary {
      let _ev-flag = _item.at("vyhovel", default: _item.at("prospel", default: _item.at("spravne", default: none)))
      let _ev-txt = lower(str(_item.at("hodnoceni", default: _item.at("vysledek", default: ""))).trim())
      if _ev-flag != none {
        _oral-rated += 1
        if _ev-flag == true { _oral-passed += 1 }
      } else if _ev-txt != "" {
        _oral-rated += 1
        if not (_ev-txt.contains("nevyhov") or _ev-txt.contains("neprosp") or _ev-txt.contains("nespln") or _ev-txt == "ne" or _ev-txt.contains("fail")) {
          _oral-passed += 1
        }
      }
    }
  }
}
#let _oral-final-passed = if ustni-vyh-raw != none { int(ustni-vyh-raw) } else { _oral-passed }
#let _oral-final-total = if ustni-cel-raw != none { int(ustni-cel-raw) } else { _oral-rated }
#let _oral-pct = if _oral-final-total > 0 {
  (float(_oral-final-passed) / float(_oral-final-total)) * 100.0
} else if ustni-skore-raw != none {
  float(ustni-skore-raw)
} else {
  none
}
#let _ = if _oral-pct != none and _oral-pct < 80.0 {
  panic("Nelze vystavit osvědčení při ústním výsledku pod 80 %.")
}
#let _oral-txt-combined = ustni-vysledek + " " + ustni-hodnoceni-raw
#for _m in _oral-txt-combined.matches(regex("([0-9]{1,3})\\s*/\\s*([0-9]{1,3})")) {
  let _n = int(_m.captures.at(0))
  let _den = int(_m.captures.at(1))
  if _den > 0 and _n <= _den and (float(_n) / float(_den)) * 100.0 < 80.0 {
    panic("Nelze vystavit osvědčení: text ústního hodnocení obsahuje poměr pod 80 %.")
  }
}
#for _m in _oral-txt-combined.matches(regex("([0-9]{1,3}(?:[.,][0-9]{1,2})?)\\s*%")) {
  let _p = float(_m.captures.at(0).replace(",", "."))
  if _p <= 100.0 and _p < 80.0 {
    panic("Nelze vystavit osvědčení: text ústního hodnocení obsahuje procento pod 80 %.")
  }
}
#let _retest-gap = d.at("odstup_opakovani_dnu", default: none)
#let _ = if _retest-gap != none and int(_retest-gap) < 15 {
  panic("Nelze vystavit osvědčení při odstupu opakované zkoušky kratším než 15 dnů.")
}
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
  [*Datum prvního vydání*], [#datum-vydani], [*Typ výtisku*], [#if je-dotisk [Dotisk dne #datum-dotisku (platnost beze změny)] else [Originál (první vydání)]],
  [*Písemný test*], [#skore-pct %], [*Ústní část zkoušky*], [#ustni-vysledek#if _oral-pct != none [ (#calc.round(_oral-pct, digits: 2) %)]],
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
      #if podepsano-qes [
        #text(size: 8.5pt, weight: "bold", fill: navy)[Kvalifikovaný elektronický podpis (QES)] \
      ] else [
        #text(size: 8.5pt, weight: "bold", fill: rgb("#902425"))[NÁVRH DOKLADU K PODPISU (DOSUD NEOPATŘENO PODPISEM)] \
      ]
      #text(size: 8pt, fill: slate)[Za Elektro Akademii Polarita a zkušební komisi:] \
      #v(1.5mm)
      #text(size: 9pt, weight: "bold")[#predseda] \
      #text(size: 8pt, fill: slate)[předseda zkušební komise]
      #v(1fr)
      #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.6pt))
      #v(1mm)
      #if podepsano-qes [
        #text(size: 7.5pt, fill: slate)[Vydáno dne #datum-vydani#if je-dotisk [ · dotisk dne #datum-dotisku] · opatřeno QES předsedy komise]
      ] else [
        #text(size: 7.5pt, fill: rgb("#902425"))[Připraveno k podpisu dne #datum-vydani#if je-dotisk [ · dotisk dne #datum-dotisku] · dosud neopatřeno podpisem]
      ]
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
