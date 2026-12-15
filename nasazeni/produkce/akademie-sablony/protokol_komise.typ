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
#let provedeno-raw = d.at("provedeno", default: none)
#let provedeno = fmt-date(provedeno-raw)
#let explicit-vydani-raw = d.at("datum_prvniho_vydani", default: d.at("datum_vydani", default: none))
#let has-explicit-vydani = explicit-vydani-raw != none and str(explicit-vydani-raw).trim() != ""
#let datum-vydani-raw = if has-explicit-vydani { explicit-vydani-raw } else { provedeno-raw }
#let datum-dotisku-raw = d.at("datum_dotisku", default: none)
#let je-dotisk-flag = d.at("je_dotisk", default: false) == true
#let je-dotisk = je-dotisk-flag or (datum-dotisku-raw != none and str(datum-dotisku-raw).trim() != "")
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

#let predseda = val-or("predseda", "")
#let clen-1 = val-or("clen_1", "")
#let clen-2 = val-or("clen_2", "")
#let termin-kod = val-or("termin_kod", val-or("term_id", val-or("term_code", "")))
#let termin-datum = val-or("termin_datum", val-or("term_date", ""))
#let schvaleny-posun-datum = val-or("schvaleny_posun_datum", val-or("termin_posun_datum", ""))
#let provedeno-iso = str(d.at("provedeno", default: "")).trim().split("T").at(0)

// Deterministická pojistka komise a data termínu:
#let _invalid-members = ("", "none", "null", "nil", "n/a", "-", "—", "--")
#let _ = if lower(predseda.trim()) in _invalid-members or lower(clen-1.trim()) in _invalid-members or lower(clen-2.trim()) in _invalid-members {
  panic("Všichni 3 členové zkušební komise (predseda, clen_1, clen_2) musí být platně vyplněni (nesmí být null/None ani prázdní).")
}
#let _ = if lower(predseda.trim()) == lower(clen-1.trim()) or lower(predseda.trim()) == lower(clen-2.trim()) or lower(clen-1.trim()) == lower(clen-2.trim()) {
  panic("Všichni 3 členové zkušební komise musí být odlišné osoby.")
}
#let _term-code-date-match = if termin-kod != "" { termin-kod.match(regex("20[0-9]{2}-[0-9]{2}-[0-9]{2}")) } else { none }
#let _expected-term-date = if schvaleny-posun-datum != "" {
  schvaleny-posun-datum
} else if termin-datum != "" {
  termin-datum
} else if _term-code-date-match != none {
  _term-code-date-match.text
} else {
  ""
}
#let _ = if _expected-term-date != "" and provedeno-iso != _expected-term-date {
  panic("Datum konání zkoušky 'provedeno' neodpovídá datu zkušebního termínu (bez schváleného posunu).")
}
#let _ = if je-dotisk and not has-explicit-vydani {
  panic("Dotisk protokolu vyžaduje explicitně doložené datum prvního vydání (datum_prvniho_vydani / datum_vydani).")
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
  panic("Neplatné datum platnost_do v protokolu: musí být přesně +3 roky od data prvního vydání (" + _expected-platnost-iso + ").")
}

#let kurz = val-or("kurz", "Elektro Akademie Polarita — Zkouška odborné způsobilosti")
#let skore-raw = d.at("skore_pct", default: none)
#let body-dosazene = d.at("pisemna_body_dosazene", default: none)
#let body-max = d.at("pisemna_body_max", default: none)
#let spravne-odpovedi = d.at("spravne_odpovedi", default: none)
#let celkem-otazek = d.at("celkem_otazek", default: none)
#let arch-vahy = d.at("arch_vahy", default: none)
#let arch-verze = val-or("arch_verze", "")
#let arch-varianta = upper(val-or("arch_varianta", ""))
#let arch-varianta-hash = val-or("arch_varianta_hash", val-or("arch_klic_sha256", ""))
#let arch-manifest-sha = val-or("arch_manifest_sha256", val-or("manifest_sha256", ""))
#let arch-manifest-raw = d.at("arch_manifest", default: none)

// Deterministická pojistka přímo v šabloně proti obcházení validátoru:
// 1) Protokol komise nikdy nepřijme samotné procento bez doložených počtů bodů / odpovědí.
#let _ = if body-dosazene == none or body-max == none {
  panic("Protokol komise vyžaduje doložené počty ze zkušebního archu (pisemna_body_dosazene / pisemna_body_max); samotné procento nelze přijmout.")
}
// 2) Ověření explicitní varianty A/B, počtu otázek a otisku proti přiloženému manifestu archu.
#let _ = if arch-varianta != "" and arch-varianta not in ("A", "B") {
  panic("Neplatná varianta zkušebního archu v protokolu komise (povoleno pouze A nebo B).")
}
#let _ = if (arch-manifest-sha != "" or arch-manifest-raw != none) and arch-varianta not in ("A", "B") {
  panic("Protokol komise s manifestem nebo otiskem archu vyžaduje explicitní volbu varianty A nebo B.")
}
#let _ = if type(arch-manifest-raw) == dictionary {
  let _m-sha = str(arch-manifest-raw.at("manifest_sha256", default: "")).trim()
  let _ = if arch-manifest-sha != "" and _m-sha != "" and arch-manifest-sha != _m-sha {
    panic("Otisk arch_manifest_sha256 neodpovídá připojenému arch_manifest.")
  }
  let _v-key = if arch-varianta == "B" { "variant_b" } else { "variant_a" }
  let _v-hash-key = if arch-varianta == "B" { "variant_b_hash" } else { "variant_a_hash" }
  let _v-rows = arch-manifest-raw.at(_v-key, default: none)
  let _ = if type(_v-rows) != array or _v-rows.len() == 0 {
    panic("Připojený arch_manifest neobsahuje platný seznam otázek pro zvolenou variantu.")
  }
  let _ = if celkem-otazek != none and int(celkem-otazek) != _v-rows.len() {
    panic("Počet otázek v protokolu komise neodpovídá zvolené variantě v arch_manifest.")
  }
  let _expected-v-hash = str(arch-manifest-raw.at(_v-hash-key, default: "")).trim()
  let _ = if arch-varianta-hash != "" and _expected-v-hash != "" and arch-varianta-hash != _expected-v-hash {
    panic("Otisk varianty archu neodpovídá zvolené variantě v arch_manifest.")
  }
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
  let _has-sheet-ref = arch-varianta != "" or arch-manifest-sha != "" or arch-varianta-hash != "" or val-or("termin_kod", "") != ""
  let _expected-q = if druh == "vedouci" { 25 } else if druh == "elektrotechnik" { 20 } else { none }
  let _ = if _has-sheet-ref and _expected-q != none and celkem-otazek != none and int(celkem-otazek) != _expected-q {
    panic("Celkový počet otázek neodpovídá zkušebnímu archu termínu pro daný stupeň způsobilosti.")
  }
  false
}
#let _ = if celkem-otazek != none and int(celkem-otazek) < 10 {
  panic("Písemná část komisionální zkoušky musí obsahovat alespoň 10 otázek.")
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
  if arch-varianta-hash != "" { "otisk varianty " + arch-varianta-hash.slice(0, calc.min(12, arch-varianta-hash.len())) } else { "" },
).filter(p => p != "")
#let arch-info-str = arch-info-parts.join(" · ")

#let _spravne-pct = if spravne-odpovedi != none and celkem-otazek != none and int(celkem-otazek) > 0 {
  (float(int(spravne-odpovedi)) / float(int(celkem-otazek))) * 100.0
} else {
  none
}
#let _written-passed = _computed-pct >= 80.0 and (_spravne-pct == none or _spravne-pct >= 80.0)
#let ustni-okruhy = d.at("ustni_okruhy", default: none)
#let ustni-konana = d.at("ustni_konana", default: _written-passed)
#let _ = if ustni-konana and (type(ustni-okruhy) != array or ustni-okruhy.len() == 0) {
  panic("Protokol komise vyžaduje neprázdný seznam ústních okruhů (ustni_okruhy).")
}
#let _oral-passed = 0
#let _oral-rated = 0
#if type(ustni-okruhy) == array {
  for _item in ustni-okruhy {
    if type(_item) == str {
      let _s = _item.trim()
      if lower(_s) in _invalid-members {
        panic("Ústní okruh v 'ustni_okruhy' nesmí být prázdný.")
      }
    } else if type(_item) == dictionary {
      let _topic = str(_item.at("okruh", default: _item.at("otazka", default: _item.at("tema", default: "")))).trim()
      if lower(_topic) in _invalid-members {
        panic("Položka v 'ustni_okruhy' musí obsahovat neprázdný název okruhu/otázky.")
      }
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
      } else {
        panic("Položka v 'ustni_okruhy' postrádá jednoznačné hodnocení (vyhověl / nevyhověl).")
      }
    } else {
      panic("Neplatná položka v 'ustni_okruhy'.")
    }
  }
}
#let _ustni-vyh-raw = d.at("ustni_vyhovujici", default: d.at("ustni_spravne", default: none))
#let _ustni-cel-raw = d.at("ustni_celkem", default: d.at("ustni_otazek", default: none))
#let _ustni-skore-raw = d.at("ustni_skore_pct", default: none)
#let _oral-final-passed = if _ustni-vyh-raw != none { int(_ustni-vyh-raw) } else { _oral-passed }
#let _oral-final-total = if _ustni-cel-raw != none { int(_ustni-cel-raw) } else { _oral-rated }
#let _oral-pct = if _oral-final-total > 0 {
  (float(_oral-final-passed) / float(_oral-final-total)) * 100.0
} else if _ustni-skore-raw != none {
  float(_ustni-skore-raw)
} else {
  none
}
#let _ = if not _written-passed and _oral-pct != none {
  panic("K ústní části zkoušky lze přistoupit až po úspěšné písemné části (>= 80 % správných odpovědí i bodů).")
}
#let _retest-gap = d.at("odstup_opakovani_dnu", default: none)
#let _ = if _retest-gap != none and int(_retest-gap) < 15 {
  panic("Opakovanou zkoušku lze vykonat nejdříve po 15 dnech od neúspěšného pokusu.")
}

#let ustni-hodnoceni = val-or("ustni_hodnoceni", val-or("ustni_vysledek", "Prokázal požadované znalosti a bezpečné pracovní postupy."))
#let ustni-vysledek-raw = val-or("ustni_vysledek", "")
#let celkovy-vyrok = upper(val-or("celkovy_vyrok", "PROSPĚL"))
#let uspel = celkovy-vyrok == "PROSPĚL"
#let _ = if uspel and not _written-passed {
  panic("Nelze vystavit kladný protokol komise (PROSPĚL) při písemném výsledku pod 80 % správných odpovědí nebo bodů.")
}
#let _ = if uspel and _oral-pct != none and _oral-pct < 80.0 {
  panic("Nelze vystavit kladný protokol komise (PROSPĚL) při ústním výsledku pod 80 %.")
}
#let _ = if uspel and _ustni-skore-raw != none and float(_ustni-skore-raw) < 80.0 {
  panic("Nelze vystavit kladný protokol komise (PROSPĚL) při ustni_skore_pct pod 80 %.")
}
#let _oral-txt-combined = ustni-hodnoceni + " " + ustni-vysledek-raw
#for _m in _oral-txt-combined.matches(regex("([0-9]{1,3})\\s*/\\s*([0-9]{1,3})")) {
  let _n = int(_m.captures.at(0))
  let _den = int(_m.captures.at(1))
  if _den > 0 and _n <= _den and uspel and (float(_n) / float(_den)) * 100.0 < 80.0 {
    panic("Nelze vystavit kladný protokol komise (PROSPĚL): text ústního hodnocení obsahuje poměr pod 80 %.")
  }
}
#for _m in _oral-txt-combined.matches(regex("([0-9]{1,3}(?:[.,][0-9]{1,2})?)\\s*%")) {
  let _p = float(_m.captures.at(0).replace(",", "."))
  if _p <= 100.0 and uspel and _p < 80.0 {
    panic("Nelze vystavit kladný protokol komise (PROSPĚL): text ústního hodnocení obsahuje procento pod 80 %.")
  }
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
  #if not ustni-konana or _computed-pct < 80.0 [
    *Ústní část zkoušky:* Nekonána — uchazeč nesplnil povinnou hranici 80 % v písemné části.
  ] else [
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
    #if _oral-pct != none [
      *Výsledek ústní části:* #_oral-final-passed / #_oral-final-total (#calc.round(_oral-pct, digits: 2) %) \
    ]
    *Hodnocení ústní části komisí:* #ustni-hodnoceni
  ]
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

#text(size: 9.5pt, weight: "bold", fill: navy)[7. Podpisy členů komise, zkoušené osoby a ověření protokolu]
#v(1.5mm)
#grid(
  columns: (1fr, 1fr, 1fr, 1fr),
  gutter: 2.5mm,
  ..((
    ("Předseda komise (QES)", predseda, "Kvalifikovaný el. podpis"),
    ("Člen komise 1", clen-1, "Vlastnoruční / el. podpis"),
    ("Člen komise 2", clen-2, "Vlastnoruční / el. podpis"),
    ("Podpis zkoušené osoby", cele-jmeno, "Vlastnoruční podpis uchazeče"),
  ).map(((role, osoba, note)) => box(
    width: 100%,
    height: 24mm,
    stroke: 0.5pt + border,
    inset: 2.2mm,
    fill: white,
  )[
    #text(size: 7.2pt, weight: "bold", fill: navy)[#role] \
    #text(size: 7.8pt, weight: "bold")[#osoba]
    #v(1fr)
    #line(length: 100%, stroke: (dash: "dotted", paint: slate, thickness: 0.5pt))
    #text(size: 6.5pt, fill: slate)[#note]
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
