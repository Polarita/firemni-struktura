"use strict";

const el = (id) => document.getElementById(id);
const cartStorageName = "polarita-obchod-v2";
const persistentOrderStorageName = "polarita-obchod-posledni-objednavka-v1";
const emailPlaceholder = "jmeno@firma.cz";
const academyStudyUrl = "https://akademie.polarita.cz/my/";
const supportEmail = "info@polarita.cz";
const supportPhone = "+420 217 217 314";
const forbiddenDefaultEmails = new Set([
    "objednavka@polarita.cz",
    "info@polarita.cz",
    "servis@polarita.cz",
    "noreply@polarita.cz",
]);
const courseOrder = {
    "AKAD-POUCENA": 1,
    "AKAD-E2A-ELEKTRO": 2,
    "AKAD-E2A-VEDOUCI": 3,
    "AKAD-TRENAZER-RT": 4,
};
const courseDetailUrls = {
    "AKAD-POUCENA": "https://www.polarita.cz/akademie/poucena/",
    "AKAD-E2A-ELEKTRO": "https://www.polarita.cz/akademie/elektrotechnik-e2a/",
    "AKAD-E2A-VEDOUCI": "https://www.polarita.cz/akademie/vedouci-elektrotechnik/",
    "AKAD-TRENAZER-RT": "https://www.polarita.cz/akademie/trenazer-rt/",
};
const courseModeBadges = {
    "AKAD-POUCENA": "100 % online · test a zápis o poučení",
    "AKAD-E2A-ELEKTRO": "Online příprava + prezenční komisionální přezkoušení",
    "AKAD-E2A-VEDOUCI": "Řízení činností · online příprava + prezenční komisionální přezkoušení",
    "AKAD-TRENAZER-RT": "100 % online trenažér · nenahrazuje zkoušku u TIČR",
};
const coursePriceHints = {
    "AKAD-POUCENA": "V ceně: 4 online lekce, test (≥ 80 %) a zápis o poučení",
    "AKAD-E2A-ELEKTRO": "V ceně: 5 online lekcí, cvičný test (≥ 80 %) a 1 termín prezenční komisionální zkoušky",
    "AKAD-E2A-VEDOUCI": "V ceně: 6 online lekcí, cvičný test (≥ 80 %) a 1 termín prezenční komisionální zkoušky",
    "AKAD-TRENAZER-RT": "V ceně: 4 opakovací lekce a neomezený online trenažér (mimo úřední poplatek TIČR)",
};

let config = null;
let catalog = [];
let cart = null;
let busy = false;
let highlightedSku = "";
let activeOrder = null;

function normalizeEmail(raw) {
    return String(raw || "").trim().toLowerCase();
}

function isForbiddenDefaultEmail(raw) {
    const normalized = normalizeEmail(raw);
    if (!normalized) return false;
    if (forbiddenDefaultEmails.has(normalized)) return true;
    if (normalized.endsWith("@polarita.test")) return true;
    return false;
}

function isValidBuyerEmail(raw) {
    const normalized = normalizeEmail(raw);
    if (!normalized || isForbiddenDefaultEmail(normalized)) return false;
    return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(normalized);
}

function isCartPermanentlyGoneError(err) {
    if (!err) return false;
    const status = Number(err.status || 0);
    if (status === 404 || status === 410) {
        return true;
    }
    if (status >= 400 && status < 500) {
        const parts = [
            err.message || "",
            err.payload && err.payload.message ? err.payload.message : "",
            err.payload && err.payload.type ? err.payload.type : "",
            err.payload && err.payload.code ? err.payload.code : "",
        ];
        const combined = parts.join(" ").toLowerCase();
        if (
            combined.includes("cart is already completed") ||
            combined.includes("cart already completed") ||
            combined.includes("completed cart") ||
            combined.includes("cart_not_found")
        ) {
            return true;
        }
    }
    return false;
}

function money(amount, code) {
    const currency = (code || "czk").toUpperCase();
    const num = Number(amount || 0);
    return new Intl.NumberFormat("cs-CZ", {
        style: "currency",
        currency,
        minimumFractionDigits: Number.isInteger(num) ? 0 : 2,
        maximumFractionDigits: 2,
    }).format(num);
}

function state() {
    try {
        return JSON.parse(sessionStorage.getItem(cartStorageName) || "{}");
    } catch (_err) {
        return {};
    }
}

function save(value) {
    sessionStorage.setItem(cartStorageName, JSON.stringify(value));
}

function loadPersistentOrder() {
    try {
        if (typeof localStorage === "undefined") return null;
        const raw = localStorage.getItem(persistentOrderStorageName);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (parsed && parsed.display_id !== undefined && parsed.display_id !== null) {
            return parsed;
        }
        return null;
    } catch (_err) {
        return null;
    }
}

function savePersistentOrder(order) {
    try {
        if (typeof localStorage === "undefined") return;
        if (order && order.display_id !== undefined && order.display_id !== null) {
            localStorage.setItem(persistentOrderStorageName, JSON.stringify(order));
        }
    } catch (_err) {
        // Ignore storage quota or restricted storage errors.
    }
}

function getQuerySelection() {
    try {
        if (typeof window === "undefined" || !window.location || !window.location.search) {
            return { sku: "", autoAdd: false };
        }
        const params = new URLSearchParams(window.location.search);
        const rawSku = String(params.get("kurz") || "").trim().toUpperCase();
        const rawAdd = String(params.get("pridat") || "").trim().toLowerCase();
        return {
            sku: rawSku,
            autoAdd: rawAdd === "1" || rawAdd === "true",
        };
    } catch (_err) {
        return { sku: "", autoAdd: false };
    }
}

function stripPridatQueryParam(sku) {
    try {
        if (typeof window === "undefined" || !window.history || typeof window.history.replaceState !== "function" || !window.location) {
            return;
        }
        const params = new URLSearchParams(window.location.search || "");
        if (!params.has("pridat")) return;
        params.delete("pridat");
        if (sku && !params.has("kurz")) {
            params.set("kurz", sku);
        }
        const qs = params.toString();
        const nextUrl = window.location.pathname + (qs ? "?" + qs : "") + (window.location.hash || "");
        window.history.replaceState(null, "", nextUrl);
    } catch (_err) {
        // Ignore history API restrictions in non-browser sandboxes.
    }
}

function productSku(product) {
    const variant = primaryVariant(product);
    return (variant && variant.sku) || (product && product.metadata && product.metadata.course_shortname) || "";
}

function detailUrlForSku(sku) {
    if (sku && Object.prototype.hasOwnProperty.call(courseDetailUrls, sku)) {
        return courseDetailUrls[sku];
    }
    return "https://www.polarita.cz/akademie/";
}

async function store(path, body, method) {
    const headers = { "x-publishable-api-key": config.publishable };
    const httpMethod = method || (body !== undefined ? "POST" : "GET");
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let response;
    try {
        response = await fetch("/store/" + path, {
            method: httpMethod,
            credentials: "omit",
            cache: "no-store",
            headers,
            body: body !== undefined ? JSON.stringify(body) : undefined,
        });
    } catch (networkErr) {
        const err = new Error("Obchod je dočasně nedostupný. Uložený košík zůstal zachován, zkuste akci prosím opakovat.");
        err.status = 0;
        err.transient = true;
        err.cause = networkErr;
        throw err;
    }
    if (!response.ok) {
        let detail = "";
        let payload = null;
        try {
            payload = await response.json();
            if (payload && payload.message) detail = " (" + payload.message + ")";
        } catch (_err) {
            detail = "";
        }
        const err = new Error("Obchod vrátil HTTP " + response.status + detail + ".");
        err.status = response.status;
        err.payload = payload;
        err.transient = response.status >= 500 || response.status === 408 || response.status === 429;
        throw err;
    }
    if (response.status === 204) return {};
    return response.json();
}

function primaryVariant(product) {
    const variants = Array.isArray(product && product.variants) ? product.variants : [];
    return variants.find((v) => v && v.calculated_price) || variants[0] || null;
}

function sortProducts(products) {
    return products.slice().sort((a, b) => {
        const skuA = productSku(a);
        const skuB = productSku(b);
        const rankA = Object.prototype.hasOwnProperty.call(courseOrder, skuA) ? courseOrder[skuA] : 99;
        const rankB = Object.prototype.hasOwnProperty.call(courseOrder, skuB) ? courseOrder[skuB] : 99;
        if (rankA !== rankB) return rankA - rankB;
        return String(a.title || "").localeCompare(String(b.title || ""), "cs");
    });
}

function createNode(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
}

function renderCatalog() {
    const list = el("katalog-seznam");
    const section = el("katalog");
    if (!list || !section) return;
    list.textContent = "";

    if (!catalog.length) {
        list.appendChild(createNode("p", "prazdny-stav", "Katalog aktuálně neobsahuje žádné publikované kurzy."));
        section.hidden = false;
        return;
    }

    catalog.forEach((product) => {
        const variant = primaryVariant(product);
        if (!variant || !variant.calculated_price) return;

        const sku = productSku(product);
        const priceAmount = variant.calculated_price.calculated_amount;
        const priceCurrency = variant.calculated_price.currency_code || "czk";
        const badgeText = courseModeBadges[sku] || "Online kurz · Akademie Polarita";
        const hint = coursePriceHints[sku] || (product.metadata && product.metadata.enrol_key_hint) || "Online přístup do Akademie Polarita po uhrazení objednávky";
        const isHighlighted = Boolean(highlightedSku && sku === highlightedSku);

        const card = createNode("article", isHighlighted ? "kurz-karta kurz-karta-vybrany" : "kurz-karta");
        card.dataset.sku = sku;
        if (isHighlighted) {
            card.setAttribute("data-selected", "true");
        }

        const metaRow = createNode("div", "kurz-meta");
        if (sku) metaRow.appendChild(createNode("span", "kurz-sku", sku));
        if (isHighlighted) metaRow.appendChild(createNode("span", "kurz-vybrany-stitek", "Vybraný kurz"));
        metaRow.appendChild(createNode("span", "kurz-typ", badgeText));
        card.appendChild(metaRow);

        card.appendChild(createNode("h2", "kurz-nazev", product.title));
        if (product.description) {
            card.appendChild(createNode("p", "kurz-popis", product.description));
        }

        const priceRow = createNode("div", "kurz-cena-radek");
        priceRow.appendChild(createNode("strong", "kurz-cena", money(priceAmount, priceCurrency)));
        priceRow.appendChild(createNode("span", "kurz-poznamka", hint));
        card.appendChild(priceRow);

        const actions = createNode("div", "kurz-akce");
        const addBtn = createNode("button", "btn-primarni", "Přidat do košíku");
        addBtn.type = "button";
        addBtn.dataset.variantId = variant.id;
        actions.appendChild(addBtn);

        const detailLink = createNode("a", "btn-sekundarni", "Detail kurzu");
        detailLink.href = detailUrlForSku(sku);
        actions.appendChild(detailLink);

        const feedback = createNode("p", "kurz-zpetna-vazba", "");
        feedback.hidden = true;
        addBtn.addEventListener("click", () => perform(() => addToCart(variant.id, product.title, feedback), {
            pendingText: "Přidávám kurz do košíku…",
            doneText: "Kurz „" + product.title + "“ je v košíku.",
            triggerBtn: addBtn,
            triggerBusyLabel: "Přidávám do košíku…",
            errorEl: feedback,
        }));

        card.appendChild(actions);
        card.appendChild(feedback);
        list.appendChild(card);
    });

    section.hidden = false;
}

function buildSupportMailto(orderRef) {
    const displayId = String(orderRef.display_id || "").replace(/^#/, "").trim();
    const courseLabel = Array.isArray(orderRef.items) && orderRef.items.length
        ? orderRef.items.map((item) => item.title + (item.sku ? " (" + item.sku + ")" : "")).join(", ")
        : "kurz Akademie Polarita";
    const buyerEmail = orderRef.email || "";
    const subject = "Objednávka #" + displayId + " — Poslat přístup znovu / ověření stavu";
    const bodyLines = [
        "Dobrý den,",
        "",
        "prosím o ověření stavu úhrady a opětovné zaslání přístupu do Akademie Polarita (bez zakládání nové objednávky).",
        "Číslo objednávky: #" + displayId,
        "Kurz: " + courseLabel,
        "E-mail účastníka: " + (buyerEmail || "(doplňte prosím e-mail z objednávky)"),
    ];
    return "mailto:" + supportEmail + "?subject=" + encodeURIComponent(subject) + "&body=" + encodeURIComponent(bodyLines.join("\n"));
}

function renderSupportPanel(targetEl, orderRef) {
    if (!targetEl) return;
    const displayId = String(orderRef.display_id || "").replace(/^#/, "").trim();
    const buyerEmail = orderRef.email || "";
    const courseLabel = Array.isArray(orderRef.items) && orderRef.items.length
        ? orderRef.items.map((item) => item.title + (item.sku ? " (" + item.sku + ")" : "")).join(", ")
        : "kurz Akademie Polarita";

    targetEl.textContent = "";
    const title = createNode("p", null, "");
    title.appendChild(createNode("strong", null, "Poslat přístup znovu a dohledání objednávky #" + displayId));
    targetEl.appendChild(title);

    targetEl.appendChild(createNode(
        "p",
        null,
        "Podpora podle čísla objednávky #" + displayId + " rozliší nedoručený e-mail, opožděnou úhradu i případné selhání zápisu a odešle přístup znovu bez zakládání nové objednávky či druhé platby."
    ));

    const refLine = createNode(
        "p",
        null,
        "Podklad pro podporu: Objednávka #" + displayId + " · Kurz: " + courseLabel + (buyerEmail ? " · E-mail: " + buyerEmail : "")
    );
    targetEl.appendChild(refLine);

    const actionsP = createNode("p", null, "");
    const mailLink = createNode("a", null, "Odeslat žádost o nové doručení na " + supportEmail);
    mailLink.href = buildSupportMailto(orderRef);
    actionsP.appendChild(mailLink);
    actionsP.appendChild(createNode("span", null, " · nebo volejte Recepce 24/7: "));
    const phoneLink = createNode("a", null, supportPhone);
    phoneLink.href = "tel:+420217217314";
    actionsP.appendChild(phoneLink);
    targetEl.appendChild(actionsP);

    targetEl.hidden = false;
}

function renderPersistentOrderBanner() {
    const box = el("posledni-objednavka-box");
    if (!box) return;
    const savedOrder = loadPersistentOrder();
    if (!savedOrder || !savedOrder.display_id) {
        box.textContent = "";
        box.hidden = true;
        return;
    }

    box.textContent = "";
    const p1 = createNode("p", null, "");
    p1.appendChild(createNode("strong", null, "Uložená poslední objednávka z tohoto prohlížeče: #" + savedOrder.display_id));
    box.appendChild(p1);

    const courseText = Array.isArray(savedOrder.items) && savedOrder.items.length
        ? savedOrder.items.map((item) => item.title + (item.sku ? " (" + item.sku + ")" : "")).join(", ")
        : "Akademie Polarita";
    box.appendChild(createNode(
        "p",
        null,
        "Kurz: " + courseText + " · Celkem " + money(savedOrder.total, savedOrder.currency_code) + (savedOrder.email ? " · E-mail: " + savedOrder.email : "")
    ));

    const openBtn = createNode("button", "btn-sekundarni", "Zobrazit pokyny k platbě a poslat přístup znovu (#" + savedOrder.display_id + ")");
    openBtn.type = "button";
    openBtn.addEventListener("click", () => {
        receipt(savedOrder);
        const panel = el("znovu-poslat-panel");
        renderSupportPanel(panel, savedOrder);
        const target = el("potvrzeno");
        if (target && typeof target.scrollIntoView === "function") {
            target.scrollIntoView({ behavior: "smooth", block: "start" });
        }
    });
    box.appendChild(openBtn);
    box.hidden = false;
}

function receipt(order) {
    activeOrder = order;
    if (el("kosik")) el("kosik").hidden = true;
    const formattedTotal = money(order.total, order.currency_code);
    const displayId = order.display_id;
    const summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě.";
    if (el("doklad")) {
        el("doklad").textContent = summary;
    }

    const payBanner = el("potvrzeno-stav-platby");
    if (payBanner) {
        payBanner.textContent = "Objednávka je přijata. Zbývá zaplatit " + formattedTotal + ".";
    }

    const detailBox = el("potvrzeno-detail");
    if (detailBox) {
        detailBox.textContent = "";
        const items = Array.isArray(order.items) ? order.items : [];
        const courseSummary = items.length
            ? items.map((item) => item.title + (item.sku ? " (" + item.sku + ")" : "") + " · " + (item.quantity || 1) + " ks").join("; ")
            : "Vybraný kurz Akademie Polarita";
        const pCourse = createNode("p", null, "");
        pCourse.appendChild(createNode("strong", null, "Zvolený kurz: "));
        pCourse.appendChild(createNode("span", null, courseSummary));
        detailBox.appendChild(pCourse);

        if (order.name) {
            const pName = createNode("p", null, "");
            pName.appendChild(createNode("strong", null, "Účastník: "));
            pName.appendChild(createNode("span", null, order.name));
            detailBox.appendChild(pName);
        }

        const pEmail = createNode("p", null, "");
        pEmail.appendChild(createNode("strong", null, "E-mail pro doručení přístupu: "));
        pEmail.appendChild(createNode("span", null, order.email || "uvedený v objednávce"));
        detailBox.appendChild(pEmail);

        const pTotal = createNode("p", null, "");
        pTotal.appendChild(createNode("strong", null, "Číslo objednávky a částka k úhradě: "));
        pTotal.appendChild(createNode("span", null, "#" + displayId + " · " + formattedTotal + " (čeká na úhradu)"));
        detailBox.appendChild(pTotal);
    }

    const payBox = el("potvrzeno-platba");
    if (payBox) {
        payBox.textContent = "";
        const heading = createNode("p", null, "");
        heading.appendChild(createNode("strong", null, "Platební postup a ověření stavu"));
        payBox.appendChild(heading);

        payBox.appendChild(createNode(
            "p",
            null,
            "Objednávka #" + displayId + " zatím není uhrazena. Uhraďte částku " + formattedTotal + " dle platebních podkladů zaslaných na váš e-mail (nebo dle smluvené platební metody) a uveďte variabilní symbol " + displayId + " (číslo objednávky)."
        ));
        payBox.appendChild(createNode(
            "p",
            null,
            "Ověření stavu: stav úhrady i zápisu do Akademie Polarita kdykoli ověříte pod číslem objednávky #" + displayId + " na " + supportEmail + " nebo telefonu " + supportPhone + ". Opakované načtení této stránky ani opakované potvrzení platby nevytvoří duplicitní objednávku ani dvojí zápis."
        ));
    }

    const stepsList = el("potvrzeno-kroky");
    if (stepsList) {
        stepsList.textContent = "";
        const primaryCourseName = (Array.isArray(order.items) && order.items[0] && order.items[0].title)
            ? order.items[0].title
            : "Akademie Polarita";
        const steps = [
            {
                title: "1. Objednávka přijata (aktuální stav)",
                body: "„Objednávka je přijata. Zbývá zaplatit " + formattedTotal + ".“ Objednávka #" + displayId + ", zvolený kurz i e-mail účastníka jsou uloženy.",
                cls: "stav-krok stav-krok-aktivni",
                current: true,
            },
            {
                title: "2. Úhrada potvrzena",
                body: "„Platbu jsme přijali. Přístup zašleme na váš e-mail.“ Po spárování platby s číslem objednávky #" + displayId + " systém provede jediný zápis bez duplicity.",
                cls: "stav-krok",
                current: false,
            },
            {
                title: "3. Kurz zpřístupněn v Akademii",
                body: "„Otevřít můj kurz " + primaryCourseName + ".“ Po ověření zápisu v Akademii dorazí odkaz přímo do zaplaceného kurzu (nový účet dostane pokyn k prvnímu přihlášení, stávající účet použije běžné přihlášení).",
                cls: "stav-krok",
                current: false,
            },
            {
                title: "4. E-mail nedorazil?",
                body: "Použijte tlačítko „Poslat přístup znovu / Podpora“ níže s číslem objednávky #" + displayId + ". Dohledáme stav bez vytváření nové objednávky.",
                cls: "stav-krok stav-krok-pomoc",
                current: false,
            },
        ];
        steps.forEach((step) => {
            const li = createNode("li", step.cls);
            if (step.current) li.setAttribute("aria-current", "step");
            li.appendChild(createNode("strong", null, step.title));
            li.appendChild(createNode("span", null, step.body));
            stepsList.appendChild(li);
        });
    }

    const resendPanel = el("znovu-poslat-panel");
    if (resendPanel) {
        resendPanel.textContent = "";
        resendPanel.hidden = true;
    }

    const openCourseLink = el("otevrit-kurz-odkaz");
    if (openCourseLink) {
        openCourseLink.href = academyStudyUrl;
    }

    if (el("potvrzeno")) {
        el("potvrzeno").hidden = false;
    }
    renderPersistentOrderBanner();
}

async function confirmCart() {
    const emailInput = el("zakaznik-email");
    const jmenoInput = el("zakaznik-jmeno");
    const snapshotEmail = (emailInput && isValidBuyerEmail(emailInput.value.trim()) ? emailInput.value.trim() : "")
        || (cart && isValidBuyerEmail(cart.email) ? cart.email : "");
    const snapshotName = (jmenoInput && jmenoInput.value.trim()) || "";
    const snapshotItems = (cart && Array.isArray(cart.items))
        ? cart.items.map((item) => ({
            title: item.title,
            sku: item.variant_sku || "",
            quantity: Number(item.quantity || 1),
            unit_price: item.unit_price,
        }))
        : [];

    const result = await store("carts/" + state().cart + "/complete", {});
    if (result.type !== "order") {
        throw new Error(result.error && result.error.message ? result.error.message : "Obchod zatím nepotvrdil dokončení objednávky.");
    }
    const order = {
        display_id: result.order.display_id,
        total: result.order.total,
        currency_code: result.order.currency_code,
        email: snapshotEmail,
        name: snapshotName,
        items: snapshotItems,
        payment_status: "unpaid",
    };
    save({ order });
    savePersistentOrder(order);
    cart = null;
    receipt(order);
}

async function readCurrentCart() {
    const cartId = state().cart;
    if (!cartId) return null;
    const fields = new URLSearchParams({
        fields: "id,completed_at,email,currency_code,total,subtotal,shipping_total,items.id,items.variant_id,items.variant_sku,items.quantity,items.title,items.unit_price,items.requires_shipping,shipping_methods.name,shipping_methods.shipping_option_id",
    });
    const data = await store("carts/" + cartId + "?" + fields);
    return data.cart;
}

function updateParticipantSummary() {
    const summaryBox = el("kosik-souhrn");
    if (!summaryBox) return;
    if (!cart || !Array.isArray(cart.items) || cart.items.length === 0) {
        summaryBox.textContent = "";
        summaryBox.hidden = true;
        return;
    }

    const emailInput = el("zakaznik-email");
    const jmenoInput = el("zakaznik-jmeno");
    const enteredEmail = emailInput ? emailInput.value.trim() : "";
    const enteredName = jmenoInput ? jmenoInput.value.trim() : "";
    const courseText = cart.items.map((item) => (
        item.title + (item.variant_sku ? " (" + item.variant_sku + ")" : "") + " · " + item.quantity + " ks"
    )).join("; ");
    const hasInPersonExam = cart.items.some((item) => (
        item.variant_sku === "AKAD-E2A-ELEKTRO" || item.variant_sku === "AKAD-E2A-VEDOUCI"
    ));

    summaryBox.textContent = "";
    const titleP = createNode("p", null, "");
    titleP.appendChild(createNode("strong", null, "Souhrn objednávky pro účastníka (jednotné převzetí údajů)"));
    summaryBox.appendChild(titleP);

    summaryBox.appendChild(createNode("p", null, "Zvolený kurz: " + courseText));
    summaryBox.appendChild(createNode(
        "p",
        null,
        "Účastník: " + (enteredName || "doplňte jméno a příjmení výše (volitelné předem)")
    ));
    summaryBox.appendChild(createNode(
        "p",
        null,
        "E-mail pro doručení přístupu do Akademie: " + (
            isValidBuyerEmail(enteredEmail)
                ? enteredEmail
                : "vyplňte vlastní platný e-mail účastníka výše"
        )
    ));
    summaryBox.appendChild(createNode("p", null, "Konečná cena: " + money(cart.total, cart.currency_code)));
    if (hasInPersonExam) {
        summaryBox.appendChild(createNode(
            "p",
            null,
            "Zahrnuje online přípravu i 1 termín prezenčního komisionálního přezkoušení. Finální osvědčení se odemkne až po vyhovující prezenční zkoušce."
        ));
    }
    summaryBox.hidden = false;
}

function renderCart() {
    const section = el("kosik");
    const itemsBox = el("kosik-polozky");
    if (!section || !itemsBox) return;

    if (!cart || !Array.isArray(cart.items) || cart.items.length === 0) {
        section.hidden = true;
        itemsBox.textContent = "";
        const multiBoxEmpty = el("kosik-vice-mist");
        if (multiBoxEmpty) {
            multiBoxEmpty.textContent = "";
            multiBoxEmpty.hidden = true;
        }
        updateParticipantSummary();
        return;
    }

    itemsBox.textContent = "";
    let totalSeats = 0;
    cart.items.forEach((item) => {
        totalSeats += Number(item.quantity || 0);
        const row = createNode("div", "kosik-radek");

        const info = createNode("div", "kosik-polozka-info");
        info.appendChild(createNode("strong", null, item.title));
        const sub = (item.variant_sku ? item.variant_sku + " · " : "") + money(item.unit_price, cart.currency_code) + " / ks";
        info.appendChild(createNode("div", "kosik-podtitul", sub));
        row.appendChild(info);

        const controls = createNode("div", "kosik-ovladani");
        const minusBtn = createNode("button", "btn-maly", "−");
        minusBtn.type = "button";
        minusBtn.setAttribute("aria-label", "Snížit množství: " + item.title);
        minusBtn.addEventListener("click", () => perform(() => updateQuantity(item.id, item.quantity - 1), {
            pendingText: "Aktualizuji košík…",
        }));

        const qty = createNode("span", "kosik-mnozstvi", item.quantity + " ×");

        const plusBtn = createNode("button", "btn-maly", "+");
        plusBtn.type = "button";
        plusBtn.setAttribute("aria-label", "Zvýšit množství: " + item.title);
        plusBtn.addEventListener("click", () => perform(() => updateQuantity(item.id, item.quantity + 1), {
            pendingText: "Aktualizuji košík…",
        }));

        const removeBtn = createNode("button", "btn-maly btn-odebrat", "Odebrat");
        removeBtn.type = "button";
        removeBtn.addEventListener("click", () => perform(() => removeItem(item.id), {
            pendingText: "Odebírám položku z košíku…",
        }));

        controls.appendChild(minusBtn);
        controls.appendChild(qty);
        controls.appendChild(plusBtn);
        controls.appendChild(removeBtn);
        row.appendChild(controls);

        itemsBox.appendChild(row);
    });

    const multiBox = el("kosik-vice-mist");
    if (multiBox) {
        if (totalSeats > 1) {
            multiBox.textContent = "Objednáváte více míst (" + totalSeats + " ks). Přístup do Akademie Polarita je vázán na konkrétního účastníka a jeho e-mail. Pro přiřazení jednotlivých míst různým osobám nebo pro firemní hromadný nákup zašlete po dokončení objednávky seznam jmen a e-mailů spolu s číslem objednávky na " + supportEmail + " (případně objednejte každé místo zvlášť na e-mail konkrétního účastníka).";
            multiBox.hidden = false;
        } else {
            multiBox.textContent = "";
            multiBox.hidden = true;
        }
    }

    const needsShipping = cart.items.some((i) => i.requires_shipping);
    if (needsShipping && cart.shipping_methods && cart.shipping_methods.length > 0) {
        el("doprava").textContent = cart.shipping_methods[0].name + " · " + money(cart.shipping_total, cart.currency_code);
    } else {
        el("doprava").textContent = "Online doručení — přístup do Akademie Polarita e-mailem · " + money(0, cart.currency_code);
    }

    el("celkem").textContent = money(cart.total, cart.currency_code);

    const emailInput = el("zakaznik-email");
    if (emailInput) {
        if (!emailInput.placeholder) {
            emailInput.placeholder = emailPlaceholder;
        }
        if (emailInput.value && isForbiddenDefaultEmail(emailInput.value)) {
            emailInput.value = "";
        }
        if (!emailInput.value && cart.email && isValidBuyerEmail(cart.email)) {
            emailInput.value = cart.email;
        }
    }

    updateParticipantSummary();
    section.hidden = false;
}

async function ensureShippingIfNeeded() {
    if (!cart || !Array.isArray(cart.items)) return;
    const needsShipping = cart.items.some((i) => i.requires_shipping);
    if (!needsShipping) return;
    if (config.shipping_option_id && !(cart.shipping_methods || []).some((s) => s.shipping_option_id === config.shipping_option_id)) {
        const options = (await store("shipping-options?" + new URLSearchParams({ cart_id: cart.id }))).shipping_options || [];
        const chosen = options.find((o) => o.id === config.shipping_option_id) || options[0];
        if (chosen) {
            await store("carts/" + cart.id + "/shipping-methods", { option_id: chosen.id });
            cart = await readCurrentCart();
        }
    }
}

async function syncCart() {
    if (!state().cart) {
        cart = null;
        renderCart();
        return null;
    }
    let loadedCart = null;
    try {
        loadedCart = await readCurrentCart();
    } catch (err) {
        if (isCartPermanentlyGoneError(err)) {
            save({});
            cart = null;
            renderCart();
            return null;
        }
        const retryErr = new Error(
            "Košík se nepodařilo načíst kvůli dočasné nedostupnosti obchodu. Uložený košík zůstal zachován, zkuste akci prosím opakovat."
        );
        retryErr.status = err && err.status ? err.status : 0;
        retryErr.transient = true;
        retryErr.cause = err;
        throw retryErr;
    }
    if (!loadedCart) {
        const retryErr = new Error(
            "Obchod vrátil neúplnou odpověď pro košík. Uložený košík zůstal zachován, zkuste akci prosím opakovat."
        );
        retryErr.transient = true;
        throw retryErr;
    }
    cart = loadedCart;
    if (cart.completed_at) {
        await confirmCart();
        return null;
    }
    await ensureShippingIfNeeded();
    renderCart();
    return cart;
}

async function addToCart(variantId, productTitle, feedbackEl) {
    el("potvrzeno").hidden = true;
    clearCheckoutMessages();
    const existingState = state();
    const existingCartId = existingState.cart;
    if (!existingCartId) {
        const rawEmail = el("zakaznik-email") ? el("zakaznik-email").value.trim() : "";
        const address = {
            first_name: "Zákazník",
            last_name: "Polarita",
            address_1: "Online objednávka",
            city: "Plzeň",
            postal_code: "30100",
            country_code: "cz",
        };
        const cartPayload = {
            region_id: config.region_id,
            shipping_address: address,
            billing_address: address,
            items: [{ variant_id: variantId, quantity: 1 }],
        };
        if (isValidBuyerEmail(rawEmail)) {
            cartPayload.email = rawEmail;
        }
        const result = await store("carts", cartPayload);
        if (!result || !result.cart || !result.cart.id) {
            throw new Error("Obchod nepotvrdil založení košíku. Zkuste akci prosím opakovat.");
        }
        save(Object.assign({}, existingState, { cart: result.cart.id, order: undefined }));
    } else {
        try {
            await store("carts/" + existingCartId + "/line-items", {
                variant_id: variantId,
                quantity: 1,
            });
        } catch (err) {
            if (isCartPermanentlyGoneError(err)) {
                save({});
                cart = null;
                renderCart();
                throw new Error("Předchozí košík již neexistuje. Klikněte prosím znovu na Přidat do košíku.");
            }
            throw err;
        }
    }
    const synced = await syncCart();
    if (!synced || !synced.id) {
        throw new Error("Přidání kurzu se nepodařilo potvrdit. Zkuste akci prosím opakovat.");
    }
    if (feedbackEl) {
        feedbackEl.textContent = "Kurz „" + (productTitle || "Akademie Polarita") + "“ byl přidán do košíku.";
        feedbackEl.hidden = false;
    }
    const kosik = el("kosik");
    if (kosik && !kosik.hidden && typeof kosik.scrollIntoView === "function") {
        kosik.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
}

async function updateQuantity(lineItemId, newQty) {
    if (!state().cart) return;
    if (newQty <= 0) {
        await removeItem(lineItemId);
        return;
    }
    try {
        await store("carts/" + state().cart + "/line-items/" + lineItemId, { quantity: newQty });
    } catch (err) {
        if (isCartPermanentlyGoneError(err)) {
            save({});
            cart = null;
            renderCart();
            throw new Error("Košík již neexistuje nebo byl dokončen. Vyberte prosím kurz znovu.");
        }
        throw err;
    }
    await syncCart();
}

async function removeItem(lineItemId) {
    if (!state().cart) return;
    try {
        await store("carts/" + state().cart + "/line-items/" + lineItemId, undefined, "DELETE");
    } catch (err) {
        if (isCartPermanentlyGoneError(err)) {
            save({});
            cart = null;
            renderCart();
            throw new Error("Košík již neexistuje nebo byl dokončen.");
        }
        throw err;
    }
    await syncCart();
}

function findCardBySku(sku) {
    const list = el("katalog-seznam");
    if (!list || !sku) return null;
    const children = list.children || [];
    for (let i = 0; i < children.length; i += 1) {
        const node = children[i];
        if (node && node.dataset && node.dataset.sku === sku) {
            return node;
        }
    }
    return null;
}

function cartContainsProduct(currentCart, sku, variantId) {
    if (!currentCart || !Array.isArray(currentCart.items)) return false;
    return currentCart.items.some((item) => (
        (variantId && item.variant_id === variantId)
        || (sku && item.variant_sku === sku)
    ));
}

async function applyQuerySelection() {
    const selection = getQuerySelection();
    if (!selection.sku) return;

    const matchedProduct = catalog.find((p) => productSku(p).toUpperCase() === selection.sku);
    if (!matchedProduct) return;

    const variant = primaryVariant(matchedProduct);
    if (!variant || !variant.id) return;

    highlightedSku = productSku(matchedProduct);
    renderCatalog();

    const selectedCard = findCardBySku(highlightedSku);
    if (selectedCard && typeof selectedCard.scrollIntoView === "function" && !selection.autoAdd) {
        selectedCard.scrollIntoView({ behavior: "smooth", block: "center" });
    }

    if (!selection.autoAdd) return;

    const currentState = state();
    if (currentState.order) {
        return;
    }

    const alreadyInCart = cartContainsProduct(cart, highlightedSku, variant.id);
    const alreadyAutoAdded = currentState.autoAddedSku === highlightedSku;
    if (!alreadyInCart && !alreadyAutoAdded) {
        await addToCart(variant.id, matchedProduct.title, null);
        const latestState = state();
        save(Object.assign({}, latestState, { autoAddedSku: highlightedSku }));
    }
    stripPridatQueryParam(highlightedSku);

    const emailField = el("zakaznik-email");
    if (emailField && typeof emailField.focus === "function") {
        emailField.focus();
    }
}

async function load() {
    const selection = getQuerySelection();
    highlightedSku = selection.sku || "";

    const response = await fetch("./katalog.json", { credentials: "omit", cache: "no-store" });
    if (!response.ok) throw new Error("Katalog zatím není dostupný.");
    config = await response.json();
    if (!config || !config.publishable || !config.region_id) {
        throw new Error("Chybí konfigurace katalogu.");
    }

    const params = new URLSearchParams({
        region_id: config.region_id,
        limit: "50",
        fields: "id,title,handle,description,metadata,variants.id,variants.sku,variants.title,variants.manage_inventory,*variants.calculated_price",
    });
    const data = await store("products?" + params);
    catalog = sortProducts(Array.isArray(data.products) ? data.products : []);
    renderCatalog();
    renderPersistentOrderBanner();

    if (state().order) {
        receipt(state().order);
        return;
    }
    await syncCart();
    await applyQuerySelection();
}

function clearCheckoutMessages() {
    const errBox = el("odeslat-chyba");
    const statusBox = el("odeslat-stav");
    if (errBox) {
        errBox.textContent = "";
        errBox.hidden = true;
    }
    if (statusBox) {
        statusBox.textContent = "";
        statusBox.hidden = true;
    }
}

async function checkout() {
    clearCheckoutMessages();
    if (!state().cart) {
        const err = new Error("Košík je prázdný. Nejprve přidejte alespoň jeden kurz.");
        err.validation = true;
        throw err;
    }

    const emailInput = el("zakaznik-email");
    const jmenoInput = el("zakaznik-jmeno");
    const email = emailInput ? emailInput.value.trim() : "";
    const jmeno = jmenoInput ? jmenoInput.value.trim() : "";

    if (!email) {
        if (emailInput) emailInput.focus();
        const err = new Error("Vyplňte prosím svůj e-mail pro doručení přístupu do Akademie Polarita.");
        err.validation = true;
        throw err;
    }
    if (isForbiddenDefaultEmail(email)) {
        if (emailInput) emailInput.focus();
        const err = new Error("Zadejte prosím vlastní e-mail kupujícího, nikoli výchozí firemní adresu Polarita.");
        err.validation = true;
        throw err;
    }
    if (!isValidBuyerEmail(email)) {
        if (emailInput) emailInput.focus();
        const err = new Error("Vyplňte prosím platný e-mail pro doručení přístupu do Akademie Polarita.");
        err.validation = true;
        throw err;
    }

    const parts = jmeno ? jmeno.split(/\s+/) : ["Zákazník", "Polarita"];
    const firstName = parts[0] || "Zákazník";
    const lastName = parts.slice(1).join(" ") || "Polarita";
    const address = {
        first_name: firstName,
        last_name: lastName,
        address_1: "Online objednávka",
        city: "Plzeň",
        postal_code: "30100",
        country_code: "cz",
    };

    try {
        await store("carts/" + state().cart, {
            email,
            billing_address: address,
            shipping_address: address,
        });

        const fields = new URLSearchParams({
            fields: "id,completed_at,email,currency_code,total,items.id,items.variant_id,items.variant_sku,items.quantity,items.title,items.unit_price,payment_collection.id,payment_collection.payment_sessions.provider_id",
        });
        cart = (await store("carts/" + state().cart + "?" + fields)).cart;
    } catch (err) {
        if (isCartPermanentlyGoneError(err)) {
            save({});
            cart = null;
            renderCart();
            throw new Error("Košík již neexistuje nebo byl dokončen. Přidejte prosím kurz znovu.");
        }
        throw err;
    }
    if (!cart.completed_at) {
        const collection = cart.payment_collection || (await store("payment-collections", { cart_id: cart.id })).payment_collection;
        if (!(collection.payment_sessions || []).some((s) => s.provider_id === "pp_system_default")) {
            await store("payment-collections/" + collection.id + "/payment-sessions", { provider_id: "pp_system_default" });
        }
    }
    await confirmCart();
}

function handleOrderLookup() {
    const numInput = el("dohledat-cislo");
    const emailInput = el("dohledat-email");
    const outBox = el("dohledat-vysledek");
    if (!outBox) return;

    const rawId = String((numInput && numInput.value) || "").replace(/^#/, "").trim();
    const rawEmail = String((emailInput && emailInput.value) || "").trim();

    if (!/^[0-9]{1,12}$/.test(rawId)) {
        outBox.textContent = "Zadejte prosím platné číslo objednávky (číslice, např. 90017).";
        outBox.hidden = false;
        if (numInput && typeof numInput.focus === "function") numInput.focus();
        return;
    }
    if (rawEmail && !isValidBuyerEmail(rawEmail)) {
        outBox.textContent = "Zadejte prosím platný vlastní e-mail uvedený v objednávce (nikoli firemní adresu Polarita).";
        outBox.hidden = false;
        if (emailInput && typeof emailInput.focus === "function") emailInput.focus();
        return;
    }

    const saved = loadPersistentOrder();
    if (saved && String(saved.display_id) === rawId) {
        const merged = Object.assign({}, saved, rawEmail ? { email: rawEmail } : {});
        renderSupportPanel(outBox, merged);
        return;
    }
    renderSupportPanel(outBox, {
        display_id: rawId,
        email: rawEmail,
        items: [],
    });
}

async function perform(action, options) {
    if (busy) return;
    const opts = options || {};
    busy = true;
    const buttons = document.querySelectorAll("button");
    buttons.forEach((b) => { b.disabled = true; });
    el("opakovat").hidden = true;
    const pendingText = opts.pendingText || "Načítám katalog kurzů…";
    el("stav").textContent = pendingText;

    const triggerBtn = opts.triggerBtn || null;
    const originalBtnLabel = triggerBtn ? triggerBtn.textContent : null;
    if (triggerBtn && opts.triggerBusyLabel) {
        triggerBtn.textContent = opts.triggerBusyLabel;
    }
    if (opts.statusEl) {
        opts.statusEl.textContent = pendingText;
        opts.statusEl.hidden = false;
    }
    if (opts.errorEl) {
        opts.errorEl.textContent = "";
        opts.errorEl.hidden = true;
    }

    try {
        await action();
        el("stav").textContent = opts.doneText || "";
        if (opts.statusEl) {
            opts.statusEl.textContent = "";
            opts.statusEl.hidden = true;
        }
    } catch (error) {
        const message = (error && error.message) || "Nastala chyba při komunikaci s obchodem.";
        el("stav").textContent = message;
        if (opts.errorEl) {
            opts.errorEl.textContent = message;
            opts.errorEl.hidden = false;
        }
        if (opts.statusEl) {
            opts.statusEl.textContent = "";
            opts.statusEl.hidden = true;
        }
        if (!(error && error.validation)) {
            el("opakovat").hidden = false;
        }
    } finally {
        busy = false;
        if (triggerBtn && originalBtnLabel !== null) {
            triggerBtn.textContent = originalBtnLabel;
        }
        document.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    }
}

if (typeof document !== "undefined" && el("odeslat")) {
    const emailField = el("zakaznik-email");
    const nameField = el("zakaznik-jmeno");
    if (emailField) {
        if (!emailField.placeholder) {
            emailField.placeholder = emailPlaceholder;
        }
        if (emailField.value && isForbiddenDefaultEmail(emailField.value)) {
            emailField.value = "";
        }
        emailField.addEventListener("input", () => {
            clearCheckoutMessages();
            updateParticipantSummary();
        });
    }
    if (nameField) {
        nameField.addEventListener("input", updateParticipantSummary);
    }

    const resendBtn = el("znovu-poslat-pristup");
    if (resendBtn) {
        resendBtn.onclick = () => {
            const targetOrder = activeOrder || state().order || loadPersistentOrder();
            if (targetOrder) {
                renderSupportPanel(el("znovu-poslat-panel"), targetOrder);
            }
        };
    }

    const lookupBtn = el("dohledat-btn");
    if (lookupBtn) {
        lookupBtn.onclick = handleOrderLookup;
    }

    el("odeslat").onclick = () => perform(checkout, {
        pendingText: "Dokončuji objednávku…",
        doneText: "Objednávka byla přijata — zkontrolujte pokyny k platbě níže.",
        triggerBtn: el("odeslat"),
        triggerBusyLabel: "Dokončuji objednávku…",
        statusEl: el("odeslat-stav"),
        errorEl: el("odeslat-chyba"),
    });
    el("novy").onclick = () => perform(async () => {
        save({});
        activeOrder = null;
        cart = null;
        clearCheckoutMessages();
        el("potvrzeno").hidden = true;
        await load();
    }, { pendingText: "Připravuji nový nákup…" });
    el("opakovat").onclick = () => perform(load, { pendingText: "Načítám katalog kurzů…" });
    perform(load, { pendingText: "Načítám katalog kurzů…" });
}
