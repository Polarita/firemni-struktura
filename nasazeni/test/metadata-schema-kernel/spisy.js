const byId = (id) => document.getElementById(id);
const stav = byId("stav");
const button = byId("zaloz");
const storageKey = "polarita-test-rozpracovane-zalozeni-spisu";

let request = 0;
let nacteniOsy = 0;
let dalsiPozice = null;
let klientiCache = [];
let aktualniStreamZdroj = "";
let aktualniCaseId = "";

const STAVY_POPIS = {
    novy: "Nový",
    v_reseni: "V řešení",
    ceka_klient: "Čeká na klienta",
    ceka_decisions: "Čeká na Decisions",
    dokonceny: "Dokončený",
    archivovany: "Archivovaný",
};
const TYPY_POPIS = {
    revize: "Revize",
    servis: "Servis",
    montaz: "Montáž",
    rozvadec: "Rozváděč",
    projekce: "Projekce",
    havarie: "Havárie P1",
    skoleni: "Školení",
    jine: "Jiné",
};
const ZDROJ_POPIS = {
    "": "Vše",
    email: "E-mail (Stalwart)",
    hovor: "Hovor (Asterisk)",
    ukol: "Úkol (Vikunja)",
    dokument: "Dokument (Paperless)",
    lhutnik: "Lhůtník",
    decisions: "Decisions",
    spis: "Spis",
    poznamka: "Poznámka",
};
const REVIZE_POPIS = {
    "ve-lhute": "Ve lhůtě",
    "blizi-se": "Blíží se",
    "po-lhute": "Po lhůtě",
    "bez-terminu": "Bez termínu",
};

function fmtDate(iso) {
    if (!iso) return "—";
    const parts = String(iso).slice(0, 10).split("-");
    return parts.length === 3 ? `${parts[2]}.${parts[1]}.${parts[0]}` : iso;
}

function makeBadge(text, cls) {
    const s = document.createElement("span");
    s.className = "badge " + cls;
    s.textContent = text;
    return s;
}

async function nactiKlienty() {
    const res = await fetch("api/klienti");
    if (!res.ok) return;
    klientiCache = await res.json();
    naplnSelectyKlientu();
    vykresliStromKlientu();
}

function naplnSelectyKlientu() {
    const fKlient = byId("filtr-klient");
    const selF = fKlient.value;
    fKlient.replaceChildren(new Option("Všichni klienti", ""));
    const oKlient = byId("objekt-klient-id");
    const vKlient = byId("v-klient");
    const selVK = vKlient.value;
    oKlient.replaceChildren();
    vKlient.replaceChildren(new Option("— bez klienta —", ""));
    const zObjekt = byId("zarizeni-objekt-id");
    zObjekt.replaceChildren();

    for (const k of klientiCache) {
        const label = `${k.nazev}${k.ico ? " (IČO " + k.ico + ")" : ""}`;
        fKlient.add(new Option(label, k.id));
        oKlient.add(new Option(label, k.id));
        vKlient.add(new Option(label, k.id));
        for (const o of k.objekty || []) {
            zObjekt.add(new Option(`${k.nazev} · ${o.kod} (${o.nazev})`, o.id));
        }
    }
    if ([...fKlient.options].some((o) => o.value === selF)) fKlient.value = selF;
    if ([...vKlient.options].some((o) => o.value === selVK)) vKlient.value = selVK;
    obnovSelectyObjektuZarizeni(vKlient.value, byId("v-objekt").value, byId("v-zarizeni").value);
}

function obnovSelectyObjektuZarizeni(klientId, vybranyObjekt, vybraneZarizeni) {
    const vObj = byId("v-objekt");
    const vZar = byId("v-zarizeni");
    vObj.replaceChildren(new Option("— bez objektu —", ""));
    vZar.replaceChildren(new Option("— bez zařízení —", ""));
    const klient = klientiCache.find((k) => k.id === klientId);
    const objekty = klient ? klient.objekty || [] : klientiCache.flatMap((k) => k.objekty || []);
    for (const o of objekty) {
        vObj.add(new Option(`${o.kod} · ${o.nazev} (${o.mesto || o.ulice || ""})`, o.id));
    }
    if (vybranyObjekt && [...vObj.options].some((o) => o.value === vybranyObjekt)) {
        vObj.value = vybranyObjekt;
    }
    const obj = objekty.find((o) => o.id === vObj.value);
    for (const z of obj ? obj.zarizeni || [] : []) {
        vZar.add(new Option(`${z.kod} · ${z.nazev} (${z.kategorie})`, z.id));
    }
    if (vybraneZarizeni && [...vZar.options].some((o) => o.value === vybraneZarizeni)) {
        vZar.value = vybraneZarizeni;
    }
}

function vykresliStromKlientu() {
    const box = byId("seznam-klientu");
    if (!klientiCache.length) {
        box.textContent = "Zatím není zapsán žádný klient ani SVJ.";
        return;
    }
    const ul = document.createElement("ul");
    for (const k of klientiCache) {
        const li = document.createElement("li");
        const strong = document.createElement("strong");
        strong.textContent = `[${k.typ.toUpperCase()}] ${k.nazev}`;
        li.append(strong, ` · IČO: ${k.ico || "—"} · ${k.pocet_objektu} obj. · ${k.pocet_spisu} spisů`);
        if ((k.objekty || []).length) {
            const oul = document.createElement("ul");
            for (const o of k.objekty) {
                const oli = document.createElement("li");
                oli.textContent = `${o.kod} — ${o.nazev} (${[o.ulice, o.mesto, o.psc].filter(Boolean).join(", ")})`;
                if (o.gps_lat != null && o.gps_lon != null) {
                    const mapa = document.createElement("a");
                    mapa.href = `https://mapy.cz/zakladni?x=${encodeURIComponent(o.gps_lon)}&y=${encodeURIComponent(o.gps_lat)}&z=17`;
                    mapa.target = "_blank";
                    mapa.rel = "noopener";
                    mapa.textContent = `GPS ${o.gps_lat.toFixed(4)}, ${o.gps_lon.toFixed(4)}`;
                    oli.append(" · ", mapa);
                }
                if ((o.zarizeni || []).length) {
                    const zTxt = o.zarizeni.map((z) => `${z.kod} (${z.nazev}${z.dalsi_revize ? ", rev. " + fmtDate(z.dalsi_revize) : ""})`).join("; ");
                    const div = document.createElement("div");
                    div.className = "muted";
                    div.textContent = "Zařízení: " + zTxt;
                    oli.append(div);
                }
                oul.append(oli);
            }
            li.append(oul);
        }
        ul.append(li);
    }
    box.replaceChildren(ul);
}

async function nactiPrehled() {
    const t0 = performance.now();
    const filtry = {
        q: byId("filtr-q").value.trim(),
        stav: byId("filtr-stav").value,
        branch_id: byId("filtr-pobocka").value,
        typ_zakazky: byId("filtr-typ").value,
        odpovedna_osoba: byId("filtr-osoba").value,
        klient_id: byId("filtr-klient").value,
        blizi_se_revize: byId("filtr-blizi").checked ? "1" : "",
    };
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(filtry)) {
        if (v) qs.set(k, v);
    }
    const res = await fetch("api/spisy" + (qs.toString() ? "?" + qs.toString() : ""));
    if (!res.ok) {
        byId("rychlost-filtru").textContent = "Přehled se nepodařilo načíst.";
        return;
    }
    const data = await res.json();
    const clientMs = Math.round(performance.now() - t0);
    byId("rychlost-filtru").textContent =
        `Nalezeno ${data.celkem} spisů · DB ${data.query_ms} ms / celkem ${clientMs} ms · blížící se revize: ${data.facety?.blizi_se_pocet ?? 0}`;

    // Doplnit facety odpovědných osob a poboček
    const fOsoba = byId("filtr-osoba");
    const selOs = fOsoba.value;
    fOsoba.replaceChildren(new Option("Všichni", ""));
    for (const os of data.facety?.odpovedni || []) fOsoba.add(new Option(os, os));
    if ([...fOsoba.options].some((o) => o.value === selOs)) fOsoba.value = selOs;

    const fPob = byId("filtr-pobocka");
    const selPob = fPob.value;
    fPob.replaceChildren(new Option("Všechny pobočky", ""));
    for (const b of data.facety?.pobocky || []) fPob.add(new Option(`CZ-${b}`, String(b)));
    if ([...fPob.options].some((o) => o.value === selPob)) fPob.value = selPob;

    const tbody = byId("tabulka-spisu");
    if (!data.spisy.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="muted">Žádný spis neodpovídá zvoleným filtrům.</td></tr>';
        return;
    }
    tbody.replaceChildren(...data.spisy.map((row) => {
        const tr = document.createElement("tr");
        tr.className = "klik" + (row.case_id === aktualniCaseId ? " vybrany" : "");
        tr.addEventListener("click", () => otevri("api/spisy/" + encodeURIComponent(row.case_id)));

        const tdSpis = tr.insertCell();
        const strong = document.createElement("strong");
        strong.textContent = row.case_id;
        const sub = document.createElement("div");
        sub.className = "muted";
        sub.textContent = `CZ-${row.branch_id}`;
        tdSpis.append(strong, sub);

        const tdHier = tr.insertCell();
        if (row.klient_nazev) {
            const kLine = document.createElement("div");
            kLine.textContent = `${row.klient_nazev}${row.klient_ico ? " (" + row.klient_ico + ")" : ""}`;
            tdHier.append(kLine);
            if (row.objekt_nazev) {
                const oLine = document.createElement("div");
                oLine.className = "muted";
                oLine.textContent = `↳ ${row.objekt_kod} · ${row.objekt_nazev}${row.zarizeni_kod ? " → " + row.zarizeni_kod : ""}`;
                tdHier.append(oLine);
            }
        } else {
            tdHier.textContent = "— bez vazby —";
            tdHier.className = "muted";
        }

        const tdPred = tr.insertCell();
        tdPred.textContent = row.predmet || "—";
        const typSub = document.createElement("div");
        typSub.className = "muted";
        typSub.textContent = TYPY_POPIS[row.typ_zakazky] || row.typ_zakazky;
        tdPred.append(typSub);

        const tdStav = tr.insertCell();
        tdStav.append(makeBadge(STAVY_POPIS[row.stav] || row.stav, "st-" + row.stav));

        tr.insertCell().textContent = row.odpovedna_osoba || "3405";

        const tdRev = tr.insertCell();
        tdRev.append(makeBadge(REVIZE_POPIS[row.stav_revize] || row.stav_revize, row.stav_revize));
        if (row.nejblizsi_revize) {
            const d = document.createElement("div");
            d.className = "muted";
            d.textContent = fmtDate(row.nejblizsi_revize);
            tdRev.append(d);
        }

        tr.insertCell().textContent = `${row.pocet_udalosti_stream} udál.`;
        return tr;
    }));
}

function vykresliHierarchiiKarty(h) {
    const odznaky = byId("karta-odznaky");
    odznaky.replaceChildren();
    const klBox = byId("h-klient");
    const obBox = byId("h-objekt");
    const zaBox = byId("h-zarizeni");

    if (!h) {
        klBox.textContent = "Nepřiřazeno (otevřete formulář níže)";
        obBox.textContent = "Nepřiřazeno";
        zaBox.textContent = "Nepřiřazeno";
        byId("v-klient").value = "";
        obnovSelectyObjektuZarizeni("", "", "");
        byId("v-predmet").value = "";
        byId("v-typ").value = "revize";
        byId("v-stav").value = "novy";
        byId("v-osoba").value = "3405";
        byId("v-termin").value = "";
        return;
    }

    odznaky.append(
        makeBadge(STAVY_POPIS[h.stav] || h.stav, "st-" + h.stav),
        makeBadge(TYPY_POPIS[h.typ_zakazky] || h.typ_zakazky, "bez-terminu"),
        makeBadge((REVIZE_POPIS[h.stav_revize] || h.stav_revize) + (h.nejblizsi_revize ? " · " + fmtDate(h.nejblizsi_revize) : ""), h.stav_revize),
    );

    klBox.replaceChildren();
    if (h.klient_nazev) {
        const s = document.createElement("strong");
        s.textContent = h.klient_nazev;
        klBox.append(s, document.createElement("br"), `Typ: ${(h.klient_typ || "").toUpperCase()} · IČO: ${h.klient_ico || "—"}`);
    } else {
        klBox.textContent = "Nepřiřazeno";
    }

    obBox.replaceChildren();
    if (h.objekt_nazev) {
        const s = document.createElement("strong");
        s.textContent = `${h.objekt_kod} · ${h.objekt_nazev}`;
        obBox.append(s, document.createElement("br"), [h.objekt_ulice, h.objekt_mesto].filter(Boolean).join(", "));
        if (h.objekt_gps_lat != null && h.objekt_gps_lon != null) {
            const mapa = document.createElement("a");
            mapa.href = `https://mapy.cz/zakladni?x=${encodeURIComponent(h.objekt_gps_lon)}&y=${encodeURIComponent(h.objekt_gps_lat)}&z=17`;
            mapa.target = "_blank";
            mapa.rel = "noopener";
            mapa.textContent = `GPS ${h.objekt_gps_lat.toFixed(4)}, ${h.objekt_gps_lon.toFixed(4)}`;
            obBox.append(document.createElement("br"), mapa);
        }
    } else {
        obBox.textContent = "Nepřiřazeno";
    }

    zaBox.replaceChildren();
    const lines = [];
    if (h.zarizeni_nazev) lines.push(`${h.zarizeni_kod} · ${h.zarizeni_nazev} (${h.zarizeni_kategorie})`);
    if (h.predmet) lines.push(`Předmět: ${h.predmet}`);
    lines.push(`Odpovídá: ${h.odpovedna_osoba || "3405"}`);
    zaBox.textContent = lines.join(" · ");

    byId("v-klient").value = h.klient_id || "";
    obnovSelectyObjektuZarizeni(h.klient_id || "", h.objekt_id || "", h.zarizeni_id || "");
    byId("v-predmet").value = h.predmet || "";
    byId("v-typ").value = h.typ_zakazky || "revize";
    byId("v-stav").value = h.stav || "novy";
    byId("v-osoba").value = h.odpovedna_osoba || "3405";
    byId("v-termin").value = h.nejblizsi_revize || "";
}

async function nactiStream(kod, current, zdroj = "") {
    aktualniStreamZdroj = zdroj;
    const stavS = byId("stav-streamu");
    const seznam = byId("stream-seznam");
    const filtryBox = byId("stream-filtry");
    stavS.textContent = "Načítám 360° Stream…";
    const url = "api/spisy/" + encodeURIComponent(kod) + "/stream" + (zdroj ? "?zdroj=" + encodeURIComponent(zdroj) : "");
    const res = await fetch(url);
    if (current !== request) return;
    if (!res.ok) {
        stavS.textContent = "360° Stream se nepodařilo načíst.";
        return;
    }
    const data = await res.json();
    if (current !== request) return;

    const pocty = data.pocty_zdroju || {};
    const celkem = Object.values(pocty).reduce((a, b) => a + b, 0);
    const zdrojePoradi = ["", "email", "hovor", "ukol", "dokument", "lhutnik", "decisions", "spis", "poznamka"];
    filtryBox.replaceChildren(...zdrojePoradi
        .filter((z) => z === "" || pocty[z])
        .map((z) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "chip" + (z === aktualniStreamZdroj ? " active" : "");
            btn.textContent = `${ZDROJ_POPIS[z] || z} (${z === "" ? celkem : pocty[z]})`;
            btn.addEventListener("click", () => nactiStream(kod, current, z));
            return btn;
        }));

    seznam.replaceChildren(...(data.udalosti || []).map((ev) => {
        const li = document.createElement("li");
        li.className = "stream-item";
        const head = document.createElement("div");
        head.className = "head";
        head.append(makeBadge(ZDROJ_POPIS[ev.zdroj] || ev.zdroj, "src-" + ev.zdroj));
        const tit = document.createElement("strong");
        tit.textContent = ev.titulek;
        const cas = document.createElement("time");
        cas.className = "muted";
        cas.dateTime = ev.cas;
        cas.textContent = new Date(ev.cas).toLocaleString("cs-CZ");
        head.append(tit, cas);
        li.append(head);

        if (ev.popis) {
            const p = document.createElement("p");
            p.className = "desc";
            p.textContent = ev.popis;
            li.append(p);
        }

        const foot = document.createElement("div");
        foot.className = "foot";
        if (ev.autor) {
            const a = document.createElement("span");
            a.textContent = "Autor: " + ev.autor;
            foot.append(a);
        }
        if (ev.odkaz_url) {
            const link = document.createElement("a");
            link.href = ev.odkaz_url;
            if (ev.odkaz_url.startsWith("https://")) {
                link.target = "_blank";
                link.rel = "noopener";
            }
            link.textContent = "Otevřít zdrojový záznam →";
            foot.append(link);
        } else if (ev.dokument) {
            foot.append(odkazNaDokument(res, ev.dokument));
        }
        if (foot.childElementCount) li.append(foot);
        return li;
    }));
    stavS.textContent = seznam.childElementCount
        ? `Zobrazeno ${seznam.childElementCount} událostí ze ${Object.keys(pocty).length} typů zdrojů.`
        : "Pro tento filtr nejsou ve Streamu žádné události.";
}

async function otevri(url, options) {
    const current = ++request;
    byId("karta").hidden = true;
    byId("osa").open = false;
    byId("udalosti").replaceChildren();
    byId("stav-osy").textContent = "";
    byId("starsi").hidden = true;
    dalsiPozice = null;
    stav.textContent = "Načítám spis…";
    const response = await fetch(url, options);
    const data = await response.json();
    if (current !== request) return;
    if (!response.ok) throw new Error(data.error || "Požadavek se nezdařil.");
    aktualniCaseId = data.case_id;
    byId("oznaceni").textContent = data.case_id;
    byId("alias").textContent = data.alias;
    byId("pobocka").textContent = String(data.branch_id);
    byId("cas").textContent = new Date(data.zalozeno).toLocaleString("cs-CZ");
    const urlSpisu = new URL(location.href);
    const otevritKnihu = urlSpisu.searchParams.get("spis") === data.case_id && (urlSpisu.searchParams.get("oddil") === "kniha" || urlSpisu.hash === "#kniha-objektu");
    history.replaceState(null, "", "?spis=" + encodeURIComponent(data.case_id) + (otevritKnihu ? "&oddil=kniha#kniha-objektu" : ""));
    byId("cislo").value = data.case_id;
    byId("karta").hidden = false;
    stav.textContent = "Spis je otevřený.";
    vykresliHierarchiiKarty(data.hierarchie || null);
    byId("prijem").textContent = "";
    byId("sken").value = "";
    byId("prevzate").replaceChildren();
    byId("kniha").reset();
    byId("zapis-revize").hidden = true;
    byId("zapis-revize").open = false;
    byId("stav-knihy").textContent = "";
    byId("terminy").replaceChildren();
    byId("vyrobni-cisla").hidden = !data.rozvadece?.length;
    byId("seznam-rozvadecu").replaceChildren(...(data.rozvadece || []).map(row => {
        const item = document.createElement("li");
        item.textContent = row.oznaceni + " · " + row.vyrobni_cislo;
        if (row.pas) {
            const odkaz = document.createElement("a");
            odkaz.href = "api/pasy/" + encodeURIComponent(data.case_id) + "/" + encodeURIComponent(row.vyrobni_cislo) + "/vyrobni-pas.pdf";
            odkaz.download = row.vyrobni_cislo + "-pas-test.pdf";
            odkaz.textContent = "Stáhnout výrobní pas a štítek (PDF)";
            item.append(" · ", odkaz);
        }
        return item;
    }));
    byId("revizni-navrh").hidden = !data.revizni_navrh;
    if (data.revizni_navrh) {
        const revize = data.revizni_navrh;
        const vysledek = revize.stav === "navrh-zaporny" ? "Záporný návrh. Závady: " + revize.zavady.join(", ") : "Kladný návrh.";
        byId("vysledek-revize").textContent = vysledek + " Čeká na odborné posouzení. Předání do provozu je zablokované.";
        byId("revize-pdf").href = "api/revize/" + encodeURIComponent(data.case_id) + "/navrh.pdf";
        const pasRevize = byId("revize-pas");
        pasRevize.hidden = !revize.vydani_pasu;
        if (revize.vydani_pasu) {
            pasRevize.href = ["api/pasy", data.case_id, revize.vyrobni_cislo, revize.vydani_pasu, "vyrobni-pas.pdf"].join("/");
            pasRevize.download = revize.vyrobni_cislo + "-podklad-revize.pdf";
        }
        byId("revize-rozhodnuti").href = revize.rozhodnuti;
    }
    byId("rozpocet").hidden = !data.ma_rozpocet;
    for (const format of ["xc4", "xlsx"]) {
        byId(format).href = "api/rozpocty/" + encodeURIComponent(data.case_id) + "/nabidka." + format;
    }
    byId("doklady-registru").hidden = !data.doklady_registru?.length;
    const typy = {FAK: "Faktura", "ORG-UOL": "Předání účetní kanceláři", VYD: "Výdejka"};
    byId("cisla-dokladu").replaceChildren(...(data.doklady_registru || []).map(doklad => {
        const polozka = document.createElement("li");
        polozka.textContent = typy[doklad.druh] + " · " + doklad.cislo;
        const pridatOdkaz = (pripona, nazev) => {
            const soubor = doklad.cislo + pripona;
            const odkaz = document.createElement("a");
            odkaz.href = "api/finance/" + encodeURIComponent(data.case_id) + "/" + encodeURIComponent(soubor);
            odkaz.download = soubor;
            odkaz.textContent = nazev;
            polozka.append(" · ", odkaz);
        };
        if (doklad.pdf_sha256) pridatOdkaz(".pdf", "Stáhnout fakturu PDF");
        if (doklad.export_sha256 && doklad.druh === "FAK") pridatOdkaz(".isdoc", "Stáhnout fakturu ISDOC");
        if (doklad.peppol_sha256) pridatOdkaz(".ubl.xml", "Stáhnout fakturu Peppol UBL");
        if (doklad.export_sha256 && doklad.druh === "ORG-UOL") pridatOdkaz(".xml", "Stáhnout účetní předávku XML");
        return polozka;
    }));
    ukazMetodiky(data);
    ukazVedeni(data.vedeni);
    ukazRiziko(data.lps);
    ukazBilanci(data.bilance_EV);
    byId("ocpp").hidden = true;
    byId("vykopy").hidden = true;
    byId("trasy").replaceChildren();
    await Promise.all([
        nactiStream(data.case_id, current, ""),
        ukazVykopy(data.case_id, current),
        ukazPrijem(data.case_id, current),
        ukazKnihu(data.case_id, current),
        ukazOcpp(data.case_id, current),
    ]);
    if (otevritKnihu && current === request) byId("kniha-objektu").scrollIntoView();
}

button.addEventListener("click", async () => {
    button.disabled = true;
    try {
        const id = sessionStorage.getItem(storageKey) || crypto.randomUUID();
        sessionStorage.setItem(storageKey, id);
        await otevri("api/spisy", {method: "POST", headers: {"Content-Type":"application/json"},
            body: JSON.stringify({pozadavek: id, branch_id: 101})});
        sessionStorage.removeItem(storageKey);
        await nactiPrehled();
    } catch (err) {
        stav.textContent = "Založení se nepodařilo ověřit. Můžete ho zopakovat. " + err.message;
    } finally {
        button.disabled = false;
    }
});

byId("hledani").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
        await otevri("api/spisy/" + encodeURIComponent(byId("cislo").value.trim()));
    } catch (err) {
        stav.textContent = err.message;
    }
});

byId("filtry-form").addEventListener("submit", (e) => { e.preventDefault(); nactiPrehled(); });
for (const id of ["filtr-stav", "filtr-pobocka", "filtr-typ", "filtr-osoba", "filtr-klient", "filtr-blizi"]) {
    byId(id).addEventListener("change", nactiPrehled);
}
byId("filtr-reset").addEventListener("click", () => {
    byId("filtry-form").reset();
    nactiPrehled();
});

byId("v-klient").addEventListener("change", () => obnovSelectyObjektuZarizeni(byId("v-klient").value, "", ""));
byId("v-objekt").addEventListener("change", () => obnovSelectyObjektuZarizeni(byId("v-klient").value, byId("v-objekt").value, ""));

byId("form-klient").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.currentTarget));
    body.branch_id = 101;
    const res = await fetch("api/klienti", {method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body)});
    const out = await res.json();
    byId("stav-hierarchie").textContent = res.ok ? `Klient „${out.nazev}“ uložen.` : (out.error || "Chyba uložení klienta.");
    if (res.ok) { e.currentTarget.reset(); await nactiKlienty(); }
});

byId("form-objekt").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.currentTarget));
    if (body.gps_lat === "") delete body.gps_lat;
    if (body.gps_lon === "") delete body.gps_lon;
    const res = await fetch("api/objekty", {method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body)});
    const out = await res.json();
    byId("stav-hierarchie").textContent = res.ok ? `Objekt „${out.kod}“ uložen.` : (out.error || "Chyba uložení objektu.");
    if (res.ok) { e.currentTarget.reset(); await nactiKlienty(); }
});

byId("form-zarizeni").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.currentTarget));
    const res = await fetch("api/zarizeni", {method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body)});
    const out = await res.json();
    byId("stav-hierarchie").textContent = res.ok ? `Zařízení „${out.kod}“ uloženo.` : (out.error || "Chyba uložení zařízení.");
    if (res.ok) { e.currentTarget.reset(); await nactiKlienty(); }
});

byId("form-vazba").addEventListener("submit", async (e) => {
    e.preventDefault();
    const kod = byId("oznaceni").textContent;
    const body = Object.fromEntries(new FormData(e.currentTarget));
    const res = await fetch("api/spisy/" + encodeURIComponent(kod) + "/vazba", {
        method: "PUT", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body),
    });
    const out = await res.json();
    byId("stav-vazby").textContent = res.ok ? "Zařazení spisu uloženo." : (out.error || "Chyba uložení.");
    if (res.ok) {
        vykresliHierarchiiKarty(out);
        await Promise.all([nactiPrehled(), nactiKlienty()]);
    }
});

byId("form-stream").addEventListener("submit", async (e) => {
    e.preventDefault();
    const kod = byId("oznaceni").textContent;
    const body = Object.fromEntries(new FormData(e.currentTarget));
    const res = await fetch("api/spisy/" + encodeURIComponent(kod) + "/stream", {
        method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body),
    });
    const out = await res.json();
    byId("stav-pridat-stream").textContent = res.ok ? "Událost přidána do 360° Streamu." : (out.error || "Chyba zápisu.");
    if (res.ok) {
        e.currentTarget.reset();
        await Promise.all([nactiStream(kod, request, ""), nactiPrehled()]);
    }
});

async function otevriOdkaz() {
    const code = new URL(location.href).searchParams.get("spis") || location.hash.slice(1);
    if (!code) {
        ++request;
        aktualniCaseId = "";
        byId("karta").hidden = true;
        stav.textContent = "";
        return;
    }
    try {
        await otevri("api/spisy/" + encodeURIComponent(code));
    } catch (err) {
        stav.textContent = err.message;
    }
}
window.addEventListener("hashchange", otevriOdkaz);
window.addEventListener("popstate", otevriOdkaz);

(async () => {
    await Promise.all([nactiKlienty(), nactiPrehled()]);
    if (location.search || location.hash) await otevriOdkaz();
})();

function ukazMetodiky(karta) {
    byId("chyba-metodik").hidden = !karta.chyba_metodik;
    byId("chyba-metodik").textContent = karta.chyba_metodik || "";
    const modely = [karta.bilance_EV, karta.vedeni, karta.lps].filter(v => v?.zdroj_metodiky);
    byId("zdroje-metodik").hidden = !modely.length;
    byId("stranky-metodik").replaceChildren(...modely.map(v => {
        const zdroj = v.zdroj_metodiky;
        const detail = document.createElement("details");
        const titulek = document.createElement("summary");
        titulek.textContent = v.metodika;
        const revize = document.createElement("p");
        revize.textContent = "Revize znalostní báze " + zdroj.revize;
        const obsah = document.createElement("pre");
        obsah.textContent = zdroj.text;
        const odkaz = document.createElement("a");
        const url = new URL("/pamet/.fs/" + zdroj.cesta.split("/").map(encodeURIComponent).join("/"), location.origin);
        url.port = "8446";
        odkaz.href = url.href;
        odkaz.textContent = "Otevřít stránku ve znalostním Vaultu";
        detail.append(titulek, revize, odkaz, obsah);
        return detail;
    }));
}

function ukazRiziko(model) {
    byId("lps").hidden = !model;
    if (!model) return;
    const cislo = text => text.replace(".", ",");
    const stavTxt = model.po_v_mezi ? "Po opatření v mezi." : "Po opatření zůstává nad mezí.";
    byId("lps-vysledek").textContent = model.metodika + " · " + model.opatreni + ". Roční podíl ztráty "
        + cislo(model.pred) + " → " + cislo(model.po) + ", modelová mez " + cislo(model.mez) + ". " + stavTxt;
    byId("lps-slozky").replaceChildren(...model.slozky.map(v => {
        const tr = document.createElement("tr");
        for (const hodnota of [v.nazev, cislo(v.cetnost_rok), cislo(v.pred), cislo(v.po)]) {
            tr.insertCell().textContent = hodnota;
        }
        return tr;
    }));
}

function ukazVedeni(model) {
    byId("vedeni").hidden = !model;
    if (!model) return;
    const cislo = value => Number(value).toLocaleString("cs-CZ", {maximumFractionDigits: 4});
    const vyber = model.vybrany_mm2 ? "Vybraný průřez " + cislo(model.vybrany_mm2) + " mm²." : "Žádná varianta nevyhovuje.";
    byId("vedeni-vysledek").textContent = [model.obvod, model.metodika, model.den, vyber,
        "Nejvyšší proud u ochrany " + cislo(model.Ik_max_u_ochrany_A) + " A."].join(" · ");
    const duvody = {zatizitelnost: "zatížitelnost nebo jištění", ubytek: "úbytek napětí",
        porucha_L_PE: "nízký poruchový proud L–PE", zkrat_L_N: "nízký zkratový proud L–N",
        vypinaci_schopnost: "vypínací schopnost"};
    byId("vedeni-varianty").replaceChildren(...model.varianty.map(v => {
        const tr = document.createElement("tr");
        const stavTxt = v.chyby.length ? v.chyby.map(k => duvody[k]).join(", ") : "Vyhovuje v modelu";
        for (const udaj of [cislo(v.prurez_mm2) + " mm²", cislo(v.Iz_A) + " A", cislo(v.dU_V) + " V",
                cislo(v.Zs_ohm) + " Ω", cislo(v.Id_LPE_min_A) + " A", cislo(v.Ik_LN_min_A) + " A", stavTxt]) {
            tr.insertCell().textContent = udaj;
        }
        return tr;
    }));
}

function ukazBilanci(bilance) {
    byId("dlm").hidden = !bilance;
    if (!bilance) return;
    const cislo = value => Number(value).toLocaleString("cs-CZ", {maximumFractionDigits: 12});
    const stavTxt = bilance.pretizene_faze.length
        ? "Přetížení " + bilance.pretizene_faze.join(", ") + ". Příděl pro nabíjení je nulový."
        : "Zatížení všech fází se vejde do limitu.";
    byId("dlm-souhrn").textContent = bilance.metodika + " · " + bilance.den + " · Soudobý příkon "
        + cislo(bilance.soudoby_prikon_W) + " W. " + stavTxt;
    byId("dlm-faze").replaceChildren(...Object.entries(bilance.faze).map(([faze, hodnoty]) => {
        const tr = document.createElement("tr");
        for (const udaj of [faze, cislo(hodnoty.soudoby_prikon_W) + " W", hodnoty.prideleno_EV_A + " A",
                 cislo(hodnoty.rezerva_po_EV_W) + " W"]) tr.insertCell().textContent = udaj;
        return tr;
    }));
    byId("dlm-vozidla").textContent = Object.entries(bilance.vozidla_A)
        .map(([vozidlo, proud]) => vozidlo + " · " + proud + " A").join(", ");
}

function odkazNaDokument(res, id) {
    const label = "Dokument " + id;
    const archive = res.headers.get("X-Polarita-Archiv");
    if (!archive || !Number.isSafeInteger(id) || id < 1) return document.createTextNode(label);
    const link = document.createElement("a");
    link.href = new URL("documents/" + id + "/details", archive).href;
    link.textContent = label;
    return link;
}

async function ukazPrijem(kod, current) {
    const res = await fetch("api/sanony/" + encodeURIComponent(kod));
    if (request !== current) return;
    if (!res.ok) {
        byId("prijem").textContent = "Potvrzení se nepodařilo načíst.";
        return;
    }
    const receipts = await res.json();
    if (request !== current) return;
    const list = byId("prevzate");
    list.replaceChildren();
    const doklad = byId("doklad");
    const vybrano = doklad.value;
    doklad.replaceChildren();
    for (const r of receipts) {
        const li = document.createElement("li");
        const when = timestamp => new Date(timestamp).toLocaleString("cs-CZ");
        li.textContent = "Převzato " + when(r.prijato) + " · termín " + when(r.termin) + " · " + r.bajtu.toLocaleString("cs-CZ") + " B";
        const states = {"v-karantene":"v karanténě", "odmitnuto":"karanténa odmítla přílohu",
            "ocr-hotovo":"uloženo v archivu, OCR dokončeno", "ke-kontrole":"uloženo v archivu, OCR vyžaduje kontrolu"};
        if (states[r.stav]) li.textContent += " · " + states[r.stav];
        list.append(li);
        const druh = r.druh_dokumentu == null ? "" : String(r.druh_dokumentu).trim().toLowerCase();
        const potvrzeno = r.druh_potvrzen === true;
        if (r.dokument && ["ocr-hotovo", "ke-kontrole"].includes(r.stav)) {
            li.append(" · ", odkazNaDokument(res, r.dokument));
            const stavDruhu = potvrzeno
                ? "potvrzený druh: " + druh
                : (r.druh_zdroj === "legacy-auto" ? "historický nepotvrzený typ (vyžaduje potvrzení)" : "neklasifikováno");
            li.append(" · " + stavDruhu + " ");
            const sel = document.createElement("select");
            sel.setAttribute("aria-label", "Druh dokumentu");
            for (const [val, txt] of [
                ["", "— vyberte druh —"],
                ["revizni-zprava", "Revizní zpráva"],
                ["revize", "Revize"],
                ["faktura", "Faktura"],
                ["objednavka", "Objednávka"],
                ["priloha", "Příloha"],
                ["jiny", "Jiný doklad"],
            ]) {
                sel.add(new Option(txt, val, false, val === druh));
            }
            const btn = document.createElement("button");
            btn.type = "button";
            btn.textContent = "Potvrdit druh";
            btn.addEventListener("click", async () => {
                if (!sel.value) {
                    byId("prijem").textContent = "Vyberte nejprve druh dokumentu.";
                    return;
                }
                btn.disabled = true;
                try {
                    const resp = await fetch("api/sanony/" + encodeURIComponent(kod) + "/" + encodeURIComponent(r.priloha) + "/druh", {
                        method: "POST",
                        headers: {"Content-Type": "application/json"},
                        body: JSON.stringify({druh_dokumentu: sel.value}),
                    });
                    const payload = await resp.json();
                    if (!resp.ok) throw new Error(payload.error || "Potvrzení druhu selhalo.");
                    byId("prijem").textContent = "Druh dokumentu potvrzen: " + payload.druh_dokumentu + ".";
                    await Promise.all([ukazPrijem(kod, current), ukazKnihu(kod, current)]);
                } catch (err) {
                    byId("prijem").textContent = err.message;
                } finally {
                    btn.disabled = false;
                }
            });
            li.append(sel, " ", btn);
        }
        if (r.dokument && r.stav === "ocr-hotovo" && potvrzeno && ["revizni-zprava", "revize"].includes(druh)) {
            doklad.add(new Option("Dokument " + r.dokument + " (" + druh + ") · " + when(r.prijato), r.priloha));
        }
    }
    if ([...doklad.options].some(option => option.value === vybrano)) doklad.value = vybrano;
    byId("zapis-revize").hidden = !doklad.options.length;
    if (!receipts.length) list.textContent = "Spis zatím nemá potvrzení.";
}

byId("sanony").addEventListener("submit", async event => {
    event.preventDefault();
    const kod = byId("oznaceni").textContent;
    const file = byId("sken").files[0];
    const current = request;
    if (!file || file.size < 1 || file.size > 64 * 1024 * 1024) {
        byId("prijem").textContent = "Zvolte neprázdné PDF do 64 MiB.";
        return;
    }
    byId("odeslat").disabled = true;
    try {
        const storage = JSON.stringify(["polarita-sanon", kod, file.name, file.size, file.lastModified]);
        const key = sessionStorage.getItem(storage) || crypto.randomUUID();
        sessionStorage.setItem(storage, key);
        byId("prijem").textContent = "Předávám PDF do karantény…";
        const res = await fetch("api/sanony/" + kod + "/" + key, {
            method:"PUT", headers:{"Content-Type":"application/pdf"}, body:file
        });
        if (res.status === 409) {
            sessionStorage.removeItem(storage);
            throw new Error("Obsah se změnil. Zkontrolujte vybraný soubor a odešlete jej znovu.");
        }
        if (!res.ok) throw new Error("Převzetí se nepodařilo potvrdit (HTTP " + res.status + ").");
        const receipt = await res.json();
        if (receipt.case_id !== kod || receipt.priloha !== key) throw new Error("Potvrzení nesouhlasí se spisem.");
        if (request === current) {
            byId("prijem").textContent = "Příjem do karantény potvrzen.";
            await Promise.all([ukazPrijem(kod, current), obnovOsu(), nactiStream(kod, current, aktualniStreamZdroj)]);
        }
    } catch (err) {
        if (request === current) byId("prijem").textContent = err.message;
    } finally {
        byId("odeslat").disabled = false;
    }
});

async function ukazKnihu(kod, current) {
    const [res, resHist] = await Promise.all([
        fetch("api/kniha/" + encodeURIComponent(kod)),
        fetch("api/kniha/" + encodeURIComponent(kod) + "/historie"),
    ]);
    if (current !== request) return;
    if (!res.ok) {
        byId("stav-knihy").textContent = "Knihu se nepodařilo načíst.";
        return;
    }
    const rows = await res.json();
    const histRows = resHist.ok ? await resHist.json() : [];
    if (current !== request) return;
    const list = byId("terminy");
    list.replaceChildren();
    if (!rows.length) list.textContent = "Platnost revizí zatím nedoložena.";
    const stavy = {"ve-lhute":"Ve lhůtě", "blizi-se":"Blíží se termín", "po-lhute":"Po lhůtě"};
    window._aktualniVerzeKnihy = {};
    for (const row of rows) {
        window._aktualniVerzeKnihy[row.objekt + "|" + row.zarizeni + "|" + row.revize] = row;
        const li = document.createElement("li");
        const badge = document.createElement("span");
        badge.classList.add("lhuta", row.stav);
        badge.textContent = stavy[row.stav];
        const den = row.platnost.split("-").reverse().join(". ");
        const verzeTxt = row.verze ? " · verze " + row.verze + (row.je_aktualni_verze === false ? " (historická)" : " (aktuální)") : "";
        li.append(row.objekt + " / " + row.zarizeni + " · ", badge,
            " · platnost do " + den + verzeTxt + " · ", odkazNaDokument(res, row.dokument));
        list.append(li);
    }
    const histBox = byId("historie-revizi");
    const histList = byId("seznam-historie-revizi");
    const aktivniRevizeIds = new Set(rows.map(r => r.revize_id).filter(Boolean));
    if (histBox && histList) {
        histList.replaceChildren();
        histBox.hidden = !histRows.length;
        for (const h of histRows) {
            const li = document.createElement("li");
            const druhH = h.druh_dokumentu == null ? "" : String(h.druh_dokumentu).trim().toLowerCase();
            const platnyDoklad = h.stav_prilohy === "ocr-hotovo" && h.druh_potvrzen === true && ["revizni-zprava", "revize"].includes(druhH);
            const jeAktivniVKnize = h.revize_id
                ? aktivniRevizeIds.has(h.revize_id)
                : (h.urcuje_aktivni_termin === true);
            let stavVerze;
            if (!h.je_aktualni_verze) {
                stavVerze = "historická verze (překonána)";
            } else if (!platnyDoklad) {
                stavVerze = h.druh_potvrzen === true
                    ? "neplatný druh/OCR — neurčuje další termín"
                    : "čeká na potvrzení druhu — neurčuje další termín";
            } else if (jeAktivniVKnize) {
                stavVerze = "aktuální — určuje další termín";
            } else {
                stavVerze = "dřívější platná revize — nahrazena novějším datem";
            }
            const duvod = h.duvod_opravy ? " · důvod: " + h.duvod_opravy : "";
            li.append(
                h.objekt + " / " + h.zarizeni + " · revize " + h.revize + " · v" + h.verze + " (" + stavVerze + ")"
                + " · platnost do " + h.platnost + duvod + " · ",
                odkazNaDokument(res, h.dokument)
            );
            histList.append(li);
        }
    }
}

byId("kniha").addEventListener("submit", async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const kod = byId("oznaceni").textContent;
    const current = request;
    const btn = form.querySelector("button");
    btn.disabled = true;
    try {
        const raw = Object.fromEntries(new FormData(form));
        const body = {
            objekt: raw.objekt,
            zarizeni: raw.zarizeni,
            priloha: raw.priloha,
            revize: raw.revize,
            upozornit: raw.upozornit,
            platnost: raw.platnost,
        };
        const opravaEl = byId("kniha-oprava");
        if (opravaEl && opravaEl.checked) {
            body.oprava = true;
            body.duvod_opravy = (raw.duvod_opravy || "").trim();
            const key = body.objekt + "|" + body.zarizeni + "|" + body.revize;
            const prev = window._aktualniVerzeKnihy && window._aktualniVerzeKnihy[key];
            if (prev && prev.verze) {
                body.ocekavana_verze = prev.verze;
                if (prev.revize_id) body.ocekavana_revize_id = prev.revize_id;
            } else if (raw.ocekavana_verze) {
                body.ocekavana_verze = Number(raw.ocekavana_verze);
            }
        }
        const res = await fetch("api/kniha/" + encodeURIComponent(kod), {method:"POST",
            headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
        const result = await res.json();
        if (current !== request) return;
        if (!res.ok) throw new Error(result.error || "Zápis se nezdařil.");
        byId("stav-knihy").textContent = result.stav === "opraveno"
            ? "Řízená oprava revize zapsána jako nová verze."
            : (result.stav === "jiz-opraveno" ? "Oprava už byla ve stejném znění zapsána." : "Revize zapsána.");
        await Promise.all([ukazKnihu(kod, current), obnovOsu(), nactiStream(kod, current, aktualniStreamZdroj), nactiPrehled()]);
    } catch (err) {
        if (current === request) byId("stav-knihy").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

async function nactiOsu(pred) {
    const current = request;
    const nacteni = ++nacteniOsy;
    const kod = byId("oznaceni").textContent;
    const stavOsy = byId("stav-osy");
    const starsi = byId("starsi");
    const list = byId("udalosti");
    if (pred === null) list.replaceChildren();
    dalsiPozice = pred;
    starsi.hidden = true;
    stavOsy.textContent = "Načítám události…";
    try {
        const path = "api/spisy/" + encodeURIComponent(kod) + "/osa";
        const res = await fetch(pred === null ? path : path + "/" + encodeURIComponent(pred));
        if (!res.ok) throw new Error();
        const page = await res.json();
        if (current !== request || nacteni !== nacteniOsy) return;
        for (const event of page.udalosti) {
            const li = document.createElement("li");
            const time = document.createElement("time");
            time.dateTime = event.cas;
            time.textContent = new Date(event.cas).toLocaleString("cs-CZ");
            li.append(time, " · ", event.popis);
            if (event.dokument) li.append(" · ", odkazNaDokument(res, event.dokument));
            list.append(li);
        }
        dalsiPozice = page.dalsi;
        stavOsy.textContent = list.childElementCount ? "" : "Spis zatím nemá zaznamenané události.";
        starsi.hidden = dalsiPozice === null;
        starsi.textContent = "Načíst starší události";
    } catch {
        if (current !== request || nacteni !== nacteniOsy) return;
        stavOsy.textContent = "Události se nepodařilo načíst.";
        starsi.textContent = "Zkusit znovu";
        starsi.hidden = false;
    }
}

function obnovOsu() {
    if (byId("osa").open && !byId("karta").hidden) return nactiOsu(null);
}
byId("osa").addEventListener("toggle", obnovOsu);
byId("starsi").addEventListener("click", () => nactiOsu(dalsiPozice));

async function ukazVykopy(kod, current) {
    const url = "api/vykopy/" + encodeURIComponent(kod);
    const response = await fetch(url);
    if (current !== request) return;
    if (!response.ok) {
        byId("vykopy").hidden = false;
        byId("trasy").textContent = "Stav výkopů se nepodařilo načíst.";
        return;
    }
    const rows = await response.json();
    if (current !== request) return;
    byId("vykopy").hidden = rows.length === 0;
    for (const row of rows) {
        const item = document.createElement("li");
        item.textContent = row.trasa + " · " + (row.duvody.length ? row.duvody.join(" ") : "Podklady jsou úplné.");
        if (row.stav === "uvolneno-test") item.textContent = row.trasa + " · Uvolněno pro den " + row.den + ".";
        if (row.stav === "pripraveno-test") {
            const submit = document.createElement("button");
            submit.type = "button";
            submit.textContent = "Uvolnit trasu";
            submit.addEventListener("click", async () => {
                submit.disabled = true;
                try {
                    const res = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"},
                        body:JSON.stringify({trasa:row.trasa, revize:row.revize})});
                    const saved = await res.json();
                    if (!res.ok) throw new Error(saved.error);
                    item.textContent = saved.trasa + " · Uvolněno pro den " + saved.den + ".";
                } catch (error) {
                    item.textContent = row.trasa + " · " + error.message;
                }
            });
            item.append(" ", submit);
        }
        byId("trasy").append(item);
    }
}

async function ukazOcpp(kod, current) {
    const seznam = byId("ocpp-stavy");
    const stavy = {Available:"K dispozici", Occupied:"Obsazený", Reserved:"Rezervovaný", Unavailable:"Nedostupný", Faulted:"Porucha"};
    try {
        const odpoved = await fetch("api/ocpp/" + encodeURIComponent(kod));
        if (!odpoved.ok) throw new Error();
        const data = await odpoved.json();
        if (current !== request) return;
        seznam.replaceChildren(...data.map(row => {
            const li = document.createElement("li");
            li.textContent = row.stanice + " · EVSE " + row.evse + ", konektor " + row.konektor + " · " +
                stavy[row.stav] + " · " + new Date(row.cas).toLocaleString("cs-CZ") + " · počet hlášení " + row.pocet;
            return li;
        }));
        byId("ocpp").hidden = data.length === 0;
    } catch {
        if (current !== request) return;
        const li = document.createElement("li");
        li.textContent = "Telemetrii se nepodařilo načíst.";
        seznam.replaceChildren(li);
        byId("ocpp").hidden = false;
    }
}
