"use strict";

const el = (id) => document.getElementById(id);
const cartStorageName = "polarita-obchod-v2";
const persistentOrderStorageName = "polarita-obchod-posledni-objednavka-v1";
const emailPlaceholder = "jmeno@firma.cz";
const academyStudyUrl = "https://akademie.polarita.cz/my/";
const supportEmail = "info@polarita.cz";
const supportPhone = "+420 217 217 314";
const paymentBank = {
    holder: "Polarita s.r.o.",
    holderAscii: "POLARITA S.R.O.",
    account: "6359094389/0800",
    iban: "CZ5508000000006359094389",
    ibanFormatted: "CZ55 0800 0000 0063 5909 4389",
    bic: "GIBACZPX",
};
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
    "AKAD-POUCENA": "100 % online · obecná příprava a test",
    "AKAD-E2A-ELEKTRO": "Online příprava + prezenční komisionální přezkoušení",
    "AKAD-E2A-VEDOUCI": "Řízení činností · online příprava + prezenční komisionální přezkoušení",
    "AKAD-TRENAZER-RT": "100 % online trenažér · nenahrazuje zkoušku u TIČR",
};
const coursePriceHints = {
    "AKAD-POUCENA": "V ceně: 4 online lekce, test (≥ 80 %) a Potvrzení o absolvování obecné online přípravy osoby poučené",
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
let lastFailedAction = null;

const shopMetrics = {
    catalogLoadMs: null,
    cartCreateMs: null,
    cartSyncMs: null,
    orderCompleteMs: null,
    orderRefreshMs: null,
    lastUpdatedAt: null,
};
if (typeof window !== "undefined") {
    window.__polaritaShopMetrics = shopMetrics;
}

function nowMs() {
    if (typeof performance !== "undefined" && typeof performance.now === "function") {
        return performance.now();
    }
    return Date.now();
}

function recordShopMetric(key, durationMs) {
    if (!Number.isFinite(durationMs) || durationMs < 0) return;
    const rounded = Math.round(durationMs * 10) / 10;
    shopMetrics[key] = rounded;
    shopMetrics.lastUpdatedAt = new Date().toISOString();
    if (key === "catalogLoadMs") {
        const catSec = el("katalog");
        if (catSec && typeof catSec.setAttribute === "function") {
            catSec.setAttribute("data-catalog-load-ms", String(rounded));
        }
    } else if (key === "cartCreateMs") {
        const cartSec = el("kosik");
        if (cartSec && typeof cartSec.setAttribute === "function") {
            cartSec.setAttribute("data-cart-create-ms", String(rounded));
        }
    }
}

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

function isCartCompletedConflictError(err) {
    if (!err) return false;
    const status = Number(err.status || 0);
    if (status === 409) {
        return true;
    }
    const parts = [
        err.message || "",
        err.payload && err.payload.message ? err.payload.message : "",
        err.payload && err.payload.type ? err.payload.type : "",
        err.payload && err.payload.code ? err.payload.code : "",
    ];
    const combined = parts.join(" ").toLowerCase();
    return (
        combined.includes("cart is already completed")
        || combined.includes("cart already completed")
        || combined.includes("completed cart")
        || combined.includes("cart_already_completed")
    );
}

function guideUserToOrderLookupAfterConflict(buyerEmail) {
    const emailInput = el("dohledat-email");
    const numInput = el("dohledat-cislo");
    const outBox = el("dohledat-vysledek");
    const lookupSection = el("dohledani-objednavky");
    const lookupForm = el("dohledat-form");
    const cleanEmail = isValidBuyerEmail(buyerEmail) ? String(buyerEmail).trim() : "";

    if (emailInput && cleanEmail) {
        emailInput.value = cleanEmail;
    }
    if (lookupSection && typeof lookupSection.setAttribute === "function") {
        lookupSection.setAttribute("data-conflict-highlight", "true");
    }
    if (lookupForm && typeof lookupForm.setAttribute === "function") {
        lookupForm.setAttribute("data-conflict-highlight", "true");
    }
    if (outBox) {
        outBox.textContent = "";
        outBox.appendChild(createNode(
            "p",
            null,
            "Objednávka z tohoto košíku již mohla být vytvořena (server vrátil stav již dokončeného košíku). Nezakládejte prosím duplicitní objednávku ani neposílejte dvojí platbu."
        ));
        outBox.appendChild(createNode(
            "p",
            null,
            "Zkontrolujte prosím potvrzovací e-mail" + (cleanEmail ? " (" + cleanEmail + ")" : "") + " a zadejte číslo objednávky níže pro ověření stavu nebo kontaktujte podporu " + supportEmail + " / " + supportPhone + "."
        ));
        outBox.hidden = false;
    }
    const retryBox = el("odeslat-opakovat-box");
    if (retryBox) {
        retryBox.hidden = true;
    }
    if (lookupSection && typeof lookupSection.scrollIntoView === "function") {
        lookupSection.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    if (numInput && typeof numInput.focus === "function") {
        numInput.focus();
    }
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
    if (amount === null || amount === undefined || amount === "") {
        return "Cena nedostupná";
    }
    const num = Number(amount);
    if (!Number.isFinite(num)) {
        return "Cena nedostupná";
    }
    const currency = (code || "czk").toUpperCase();
    return new Intl.NumberFormat("cs-CZ", {
        style: "currency",
        currency,
        minimumFractionDigits: Number.isInteger(num) ? 0 : 2,
        maximumFractionDigits: 2,
    }).format(num);
}

function hasValidPrice(amount) {
    if (amount === null || amount === undefined || amount === "") return false;
    const num = Number(amount);
    return Number.isFinite(num) && num > 0;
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
            return Object.assign({}, parsed, { live_verified: false });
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

function clearPersistentOrder() {
    try {
        if (typeof localStorage === "undefined") return;
        localStorage.removeItem(persistentOrderStorageName);
    } catch (_err) {
        // Ignore restricted storage errors.
    }
}

const CONTACT_FIELD_IDS = [
    "zakaznik-email",
    "zakaznik-jmeno",
    "zakaznik-telefon",
    "zakaznik-firma",
    "zakaznik-ico",
    "zakaznik-poznamka",
];

const LOOKUP_FIELD_IDS = [
    "dohledat-cislo",
    "dohledat-email",
];

function clearContactFields(includeLookup) {
    const ids = includeLookup === false ? CONTACT_FIELD_IDS : CONTACT_FIELD_IDS.concat(LOOKUP_FIELD_IDS);
    ids.forEach((fieldId) => {
        const node = el(fieldId);
        if (node && typeof node.value !== "undefined") {
            node.value = "";
        }
    });
    const kosik = el("kosik");
    if (kosik && typeof kosik.querySelectorAll === "function") {
        kosik.querySelectorAll("input, textarea").forEach((node) => {
            if (node && typeof node.value !== "undefined") {
                node.value = "";
            }
        });
    }
}

function getQuerySelection() {
    try {
        if (typeof window === "undefined" || !window.location) {
            return { sku: "", autoAdd: false, orderId: "", cartId: "" };
        }
        const searchStr = String(window.location.search || "");
        const params = new URLSearchParams(searchStr);
        const rawSku = String(params.get("kurz") || "").trim().toUpperCase();
        const rawAdd = String(params.get("pridat") || "").trim().toLowerCase();
        const rawCart = String(params.get("kosik") || params.get("cart_id") || "").trim();
        const validCartId = /^cart_[A-Za-z0-9_-]{4,80}$/.test(rawCart) ? rawCart : "";
        let rawOrderId = String(
            params.get("order") || params.get("order_id") || params.get("objednavka") || ""
        ).trim();
        if (!rawOrderId && window.location.hash) {
            const hashBody = String(window.location.hash || "").replace(/^#[!?]?/, "");
            if (hashBody && hashBody.includes("=")) {
                const hashParams = new URLSearchParams(hashBody);
                rawOrderId = String(
                    hashParams.get("order") || hashParams.get("order_id") || hashParams.get("objednavka") || ""
                ).trim();
            }
        }
        return {
            sku: rawSku,
            autoAdd: rawAdd === "1" || rawAdd === "true",
            orderId: rawOrderId,
            cartId: validCartId,
        };
    } catch (_err) {
        return { sku: "", autoAdd: false, orderId: "", cartId: "" };
    }
}

function stripPridatQueryParam(sku) {
    try {
        if (typeof window === "undefined" || !window.history || typeof window.history.replaceState !== "function" || !window.location) {
            return;
        }
        const params = new URLSearchParams(window.location.search || "");
        if (!params.has("pridat") && !params.has("kosik") && !params.has("cart_id")) return;
        params.delete("pridat");
        params.delete("kosik");
        params.delete("cart_id");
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

function stripOrderAndSelectionUrlParams() {
    try {
        if (typeof window === "undefined" || !window.history || typeof window.history.replaceState !== "function" || !window.location) {
            return;
        }
        const params = new URLSearchParams(window.location.search || "");
        let changed = false;
        ["order", "order_id", "objednavka", "kurz", "pridat", "kosik", "cart_id"].forEach((key) => {
            if (params.has(key)) {
                params.delete(key);
                changed = true;
            }
        });
        let nextHash = String(window.location.hash || "");
        if (nextHash && /(?:#|&|\?|^)(?:order|order_id|objednavka)=|^#potvrzeno\b/i.test(nextHash)) {
            nextHash = "";
            changed = true;
        }
        if (!changed) return;
        const qs = params.toString();
        const nextUrl = window.location.pathname + (qs ? "?" + qs : "") + nextHash;
        window.history.replaceState(null, "", nextUrl);
    } catch (_err) {
        // Ignore history API restrictions in non-browser sandboxes.
    }
}

function productSku(product) {
    const variant = primaryVariant(product);
    return (variant && variant.sku) || (product && product.metadata && product.metadata.course_shortname) || "";
}

function isEuShopHost() {
    try {
        if (typeof window === "undefined" || !window.location) return false;
        const host = String(window.location.hostname || "").trim().toLowerCase();
        return host === "polarita.eu" || host.endsWith(".polarita.eu");
    } catch (_err) {
        return false;
    }
}

function appendEuCartContinuityParams(baseUrl) {
    if (!isEuShopHost()) return baseUrl;
    const params = new URLSearchParams();
    params.set("obchod", "eu");
    const activeCartId = (cart && cart.id) || state().cart || "";
    if (activeCartId && /^cart_[A-Za-z0-9_-]{4,80}$/.test(String(activeCartId))) {
        params.set("kosik", String(activeCartId));
    }
    const sep = baseUrl.includes("?") ? "&" : "?";
    return baseUrl + sep + params.toString();
}

function detailUrlForSku(sku) {
    const baseUrl = (sku && Object.prototype.hasOwnProperty.call(courseDetailUrls, sku))
        ? courseDetailUrls[sku]
        : "https://www.polarita.cz/akademie/";
    return appendEuCartContinuityParams(baseUrl);
}

function syncEuCrossDomainLinks() {
    if (!isEuShopHost()) return;
    if (typeof document === "undefined") return;
    const list = el("katalog-seznam");
    if (list && typeof list.querySelectorAll === "function") {
        list.querySelectorAll("a[data-detail-sku]").forEach((link) => {
            const sku = (link.dataset && link.dataset.detailSku) || "";
            link.href = detailUrlForSku(sku);
        });
    } else if (list && Array.isArray(list.children)) {
        const visit = (node) => {
            if (!node) return;
            if (node.tagName === "A" && node.dataset && node.dataset.detailSku) {
                node.href = detailUrlForSku(node.dataset.detailSku);
            }
            (node.children || []).forEach(visit);
        };
        visit(list);
    }
    if (typeof document.querySelectorAll === "function") {
        document.querySelectorAll('a[href^="https://www.polarita.cz/akademie/"]').forEach((link) => {
            const rawHref = String(link.href || "");
            const cleanBase = rawHref.split("?")[0];
            link.href = appendEuCartContinuityParams(cleanBase);
        });
    }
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
        const priceAvailable = hasValidPrice(priceAmount);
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
        priceRow.appendChild(createNode("strong", "kurz-cena", priceAvailable ? money(priceAmount, priceCurrency) : "Cena nedostupná"));
        priceRow.appendChild(createNode("span", "kurz-poznamka", hint));
        card.appendChild(priceRow);

        const actions = createNode("div", "kurz-akce");
        const addBtn = createNode("button", "btn-primarni", priceAvailable ? "Přidat do košíku" : "Cena nedostupná");
        addBtn.type = "button";
        addBtn.dataset.variantId = variant.id;
        if (!priceAvailable) {
            addBtn.disabled = true;
        }
        actions.appendChild(addBtn);

        const detailLink = createNode("a", "btn-sekundarni", "Detail kurzu");
        detailLink.dataset.detailSku = sku;
        detailLink.href = detailUrlForSku(sku);
        actions.appendChild(detailLink);

        const feedback = createNode("p", "kurz-zpetna-vazba", "");
        feedback.hidden = true;
        const retryBox = createNode("div", "chyba-akce-radek", "");
        retryBox.hidden = true;
        const runAddCourse = () => perform(() => addToCart(variant.id, product.title, feedback), {
            pendingText: "Přidávám kurz do košíku…",
            doneText: "Kurz „" + product.title + "“ je v košíku.",
            triggerBtn: addBtn,
            triggerBusyLabel: "Přidávám do košíku…",
            errorEl: feedback,
            retryContainer: retryBox,
            retryLabel: "Zkusit znovu",
        });
        addBtn.addEventListener("click", runAddCourse);

        card.appendChild(actions);
        card.appendChild(feedback);
        card.appendChild(retryBox);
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
        "Kurz: " + courseText
            + (hasValidPrice(savedOrder.total) ? " · Celkem " + money(savedOrder.total, savedOrder.currency_code) : " · Částka k ověření na serveru")
            + (savedOrder.email ? " · E-mail: " + savedOrder.email : "")
    ));

    const savedState = computeOrderPaymentState(Object.assign({}, savedOrder, { live_verified: true }));
    let openBtnLabel = "Ověřit stav a zobrazit pokyny k platbě (#" + savedOrder.display_id + ")";
    if (savedState.isCanceled) {
        openBtnLabel = "Zobrazit přehled stornované objednávky (#" + savedOrder.display_id + ")";
    } else if (savedState.isPaid) {
        openBtnLabel = "Zobrazit potvrzení úhrady a přístup (#" + savedOrder.display_id + ")";
    } else if (savedState.isRefunded) {
        openBtnLabel = "Zobrazit přehled objednávky a refundace (#" + savedOrder.display_id + ")";
    } else if (savedState.isPartiallyPaid) {
        openBtnLabel = "Ověřit a zobrazit zbývající doplatek (#" + savedOrder.display_id + ")";
    }
    const openBtn = createNode("button", "btn-sekundarni", openBtnLabel);
    openBtn.type = "button";
    openBtn.addEventListener("click", () => {
        const panel = el("znovu-poslat-panel");
        const scrollToReceipt = () => {
            const target = el("potvrzeno");
            if (target && typeof target.scrollIntoView === "function") {
                target.scrollIntoView({ behavior: "smooth", block: "start" });
            }
        };
        perform(async () => {
            const liveOrder = await refreshOrderStatus(savedOrder);
            receipt(liveOrder);
            renderSupportPanel(panel, liveOrder);
            scrollToReceipt();
        }, {
            pendingText: "Ověřuji stav objednávky na serveru…",
            doneText: "",
        });
    });
    box.appendChild(openBtn);
    box.hidden = false;
}

function formatSpaydAmount(rawTotal) {
    const num = Number(rawTotal);
    if (!Number.isFinite(num) || num <= 0) return "";
    return num.toFixed(2);
}

function extractBackendVs(orderObj) {
    if (!orderObj || typeof orderObj !== "object") return "";
    const meta = orderObj.metadata && typeof orderObj.metadata === "object" ? orderObj.metadata : null;
    const candidates = [
        orderObj.vs,
        orderObj.variable_symbol,
        orderObj.payment_vs,
        meta && meta.vs,
        meta && meta.variable_symbol,
        meta && meta.payment_vs,
    ];
    for (let i = 0; i < candidates.length; i += 1) {
        const raw = candidates[i];
        if (raw === undefined || raw === null) continue;
        const clean = String(raw).trim();
        if (/^[0-9]{1,10}$/.test(clean) && Number(clean) > 0) {
            return clean;
        }
    }
    return "";
}

function hashFullOrderIdTo10DigitVs(fullDigits) {
    const text = String(fullDigits || "");
    let h1 = 0x811c9dc5;
    let h2 = 0x9e3779b9;
    for (let i = 0; i < text.length; i += 1) {
        const ch = text.charCodeAt(i);
        h1 ^= ch;
        h1 = Math.imul(h1, 0x01000193) >>> 0;
        h2 ^= (ch + ((i + 1) * 31)) & 0xff;
        h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
    }
    h1 ^= h1 >>> 16;
    h1 = Math.imul(h1, 0x7feb352d) >>> 0;
    h2 ^= h2 >>> 15;
    h2 = Math.imul(h2, 0x846ca68b) >>> 0;
    const hi = 10000 + (h1 % 90000);
    const lo = h2 % 100000;
    return String(hi) + String(lo).padStart(5, "0");
}

function normalizeSpaydVs(rawDisplayId, orderObj) {
    const backendVs = extractBackendVs(orderObj) || (rawDisplayId && typeof rawDisplayId === "object" ? extractBackendVs(rawDisplayId) : "");
    if (backendVs) return backendVs;
    const rawVal = rawDisplayId && typeof rawDisplayId === "object" ? rawDisplayId.display_id : rawDisplayId;
    const digits = String(rawVal || "").replace(/[^0-9]/g, "");
    if (!digits) return "";
    if (digits.length <= 10) return digits;
    return hashFullOrderIdTo10DigitVs(digits);
}

function resolveOrderVs(order) {
    if (!order || typeof order !== "object") return "";
    if (order.vs_allocation_failed === true || order.vs_collision === true || order.vs_server_verified === false) {
        return "";
    }
    const backendVs = extractBackendVs(order);
    if (backendVs) return backendVs;
    return normalizeSpaydVs(order.display_id, order);
}

async function ensureServerAuthoritativeVs(order) {
    if (!order || typeof order !== "object") return order;
    const preState = computeOrderPaymentState(order);
    const keepSettledStatusOnVsFailure = Boolean(
        order.id && (preState.isPaid || preState.isCanceled || preState.isRefunded)
    );
    const buildBlockedOrder = (message, isCollision) => Object.assign({}, order, {
        payment_status: "unverified",
        vs: undefined,
        variable_symbol: undefined,
        vs_source: undefined,
        vs_server_verified: false,
        vs_allocation_failed: true,
        vs_collision: Boolean(isCollision),
        verification_failed: true,
        live_verified: false,
        verification_error: message,
    });
    if (!order.id || !config || !config.publishable) {
        if (keepSettledStatusOnVsFailure) {
            return order;
        }
        return buildBlockedOrder(
            "Nelze ověřit ani přidělit variabilní symbol na serveru bez platného ID objednávky a konfigurace — kontaktujte prosím podporu (" + supportEmail + ", tel. " + supportPhone + ").",
            false
        );
    }
    // VŽDY vyžaduj autoritativní serverové potvrzení přes /store/polarita-vs — i když má objednávka
    // v metadata historické variable_symbol / vs! Nikdy nevykresluj QR z lokálních metadat bez potvrzení registru.
    try {
        const resp = await store("polarita-vs", {
            order_id: String(order.id),
            display_id: order.display_id !== undefined && order.display_id !== null ? String(order.display_id) : undefined,
        });
        const serverVs = extractBackendVs(resp);
        if (serverVs) {
            const mergedMeta = Object.assign(
                {},
                order.metadata && typeof order.metadata === "object" ? order.metadata : {},
                { variable_symbol: serverVs, vs: serverVs }
            );
            return Object.assign({}, order, {
                vs: serverVs,
                variable_symbol: serverVs,
                vs_source: "server_db",
                vs_server_verified: true,
                vs_allocation_failed: false,
                vs_collision: false,
                metadata: mergedMeta,
            });
        }
        if (keepSettledStatusOnVsFailure) {
            return order;
        }
        // HTTP 200 s { vs: null } nebo neplatným/prázdným VS -> fail-closed stejně jako 503, bez lokálního QR!
        return buildBlockedOrder(
            "Server nevrátil platný autoritativní variabilní symbol — platbu neodesílejte a kontaktujte podporu (" + supportEmail + ", tel. " + supportPhone + ").",
            false
        );
    } catch (err) {
        if (keepSettledStatusOnVsFailure) {
            return order;
        }
        const statusCode = Number(err && err.status) || 0;
        const isCollision = statusCode === 409;
        const msg = isCollision
            ? "Byl zjištěn rozpor nebo kolize variabilního symbolu objednávky (HTTP 409) — platbu neodesílejte a kontaktujte podporu (" + supportEmail + ", tel. " + supportPhone + ")."
            : (((err && err.message) || "Nepodařilo se ověřit variabilní symbol na serveru.") + " Platbu neodesílejte a kontaktujte podporu (" + supportEmail + ", tel. " + supportPhone + ").");
        // Selhání /store/polarita-vs (HTTP 409 / 404 / 503 / síťová chyba) blokuje QR VŽDY, i při historickém metadata.vs!
        return buildBlockedOrder(msg, isCollision);
    }
}

function roundMoney(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return 0;
    return Math.round(num * 100) / 100;
}

function extractPaidTotal(orderObj) {
    if (!orderObj || typeof orderObj !== "object") return 0;
    let best = 0;
    const meta = orderObj.metadata && typeof orderObj.metadata === "object" ? orderObj.metadata : null;
    const directCandidates = [
        orderObj.paid_total,
        orderObj.captured_total,
        orderObj.summary && orderObj.summary.paid_total,
        orderObj.summary && orderObj.summary.captured_total,
        meta && meta.paid_total,
        meta && meta.cs_paid_total,
    ];
    for (let i = 0; i < directCandidates.length; i += 1) {
        const val = Number(directCandidates[i]);
        if (Number.isFinite(val) && val > best) {
            best = val;
        }
    }
    const collections = Array.isArray(orderObj.payment_collections) ? orderObj.payment_collections : [];
    let collectionCapturedSum = 0;
    collections.forEach((pc) => {
        if (!pc || typeof pc !== "object") return;
        const pcCaptured = Number(pc.captured_amount);
        if (Number.isFinite(pcCaptured) && pcCaptured > 0) {
            collectionCapturedSum += pcCaptured;
            return;
        }
        const payments = Array.isArray(pc.payments) ? pc.payments : [];
        let paySum = 0;
        payments.forEach((p) => {
            if (!p || typeof p !== "object") return;
            const pStatus = String(p.status || "").trim().toLowerCase();
            if (p.captured_at || pStatus === "captured" || pStatus === "paid") {
                const amt = Number(p.amount || 0);
                if (Number.isFinite(amt) && amt > 0) paySum += amt;
            }
        });
        if (paySum > 0) {
            collectionCapturedSum += paySum;
        } else {
            const pcStatus = String(pc.status || "").trim().toLowerCase();
            if (pcStatus === "completed" || pcStatus === "captured") {
                const pcAmt = Number(pc.amount || 0);
                if (Number.isFinite(pcAmt) && pcAmt > 0) collectionCapturedSum += pcAmt;
            }
        }
    });
    if (collectionCapturedSum > best) {
        best = collectionCapturedSum;
    }
    return roundMoney(best);
}

function extractRefundedTotal(orderObj) {
    if (!orderObj || typeof orderObj !== "object") return 0;
    let best = 0;
    const meta = orderObj.metadata && typeof orderObj.metadata === "object" ? orderObj.metadata : null;
    const directCandidates = [
        orderObj.refunded_total,
        orderObj.summary && orderObj.summary.refunded_total,
        meta && meta.refunded_total,
    ];
    for (let i = 0; i < directCandidates.length; i += 1) {
        const val = Number(directCandidates[i]);
        if (Number.isFinite(val) && val > best) {
            best = val;
        }
    }
    const collections = Array.isArray(orderObj.payment_collections) ? orderObj.payment_collections : [];
    let collectionRefundSum = 0;
    collections.forEach((pc) => {
        if (!pc || typeof pc !== "object") return;
        const pcRefunded = Number(pc.refunded_amount);
        if (Number.isFinite(pcRefunded) && pcRefunded > 0) {
            collectionRefundSum += pcRefunded;
            return;
        }
        const payments = Array.isArray(pc.payments) ? pc.payments : [];
        payments.forEach((p) => {
            if (!p || typeof p !== "object") return;
            const pRefunded = Number(p.refunded_amount);
            if (Number.isFinite(pRefunded) && pRefunded > 0) {
                collectionRefundSum += pRefunded;
                return;
            }
            const refunds = Array.isArray(p.refunds) ? p.refunds : [];
            refunds.forEach((rf) => {
                const amt = Number(rf && rf.amount);
                if (Number.isFinite(amt) && amt > 0) {
                    collectionRefundSum += amt;
                }
            });
        });
    });
    if (collectionRefundSum > best) {
        best = collectionRefundSum;
    }
    return roundMoney(best);
}

function computeOrderPaymentState(orderObj) {
    if (!orderObj || typeof orderObj !== "object") {
        return {
            status: "unpaid",
            normalizedStatus: "unpaid",
            orderTotal: 0,
            paidTotal: 0,
            refundedTotal: 0,
            netPaidTotal: 0,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: false,
            isUnverified: false,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "",
        };
    }

    const rawOrderTotal = orderObj.total !== undefined && orderObj.total !== null
        ? Number(orderObj.total)
        : Number((orderObj.summary && orderObj.summary.current_order_total) || 0);
    const orderTotal = Number.isFinite(rawOrderTotal) && rawOrderTotal > 0 ? roundMoney(rawOrderTotal) : 0;
    let paidTotal = extractPaidTotal(orderObj);
    let refundedTotal = extractRefundedTotal(orderObj);
    const meta = orderObj.metadata && typeof orderObj.metadata === "object" ? orderObj.metadata : null;
    const rawOrderStatus = String(orderObj.status || orderObj.order_status || "").trim().toLowerCase();
    const rawMetaOrderStatus = meta ? String(meta.status || meta.order_status || "").trim().toLowerCase() : "";
    const rawStatus = String(orderObj.payment_status || "").trim().toLowerCase();
    const rawMetaStatus = meta ? String(meta.payment_status || "").trim().toLowerCase() : "";
    const allPaymentStatuses = new Set([rawStatus, rawMetaStatus].filter(Boolean));
    const hasPayStatus = (...names) => names.some((n) => allPaymentStatuses.has(n));
    const isCanceledOrder = (
        rawOrderStatus === "canceled"
        || rawOrderStatus === "cancelled"
        || rawMetaOrderStatus === "canceled"
        || rawMetaOrderStatus === "cancelled"
        || hasPayStatus("canceled", "cancelled")
    );

    // 1. Live verification failure (HTTP 503 / network / timeout / missing live check / missing server VS / missing amount or currency)
    if (
        orderObj.verification_failed === true
        || orderObj.live_verified === false
        || orderObj.vs_allocation_failed === true
        || orderObj.vs_collision === true
        || orderObj.amount_unverified === true
        || orderObj.currency_unverified === true
        || hasPayStatus("unverified")
    ) {
        const netPaid = Math.max(0, roundMoney(paidTotal - refundedTotal));
        const defaultMsg = orderObj.live_verified === false
            ? "Stav objednávky nebyl živě ověřen na serveru."
            : "Stav úhrady se nepodařilo ověřit na serveru.";
        return {
            status: "unverified",
            normalizedStatus: "unverified",
            orderTotal,
            paidTotal,
            refundedTotal,
            netPaidTotal: netPaid,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: false,
            isUnverified: true,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: String(orderObj.verification_error || defaultMsg),
        };
    }

    // 2. Full or partial refund — NEVER triggers a new payment prompt or QR code
    const isExplicitFullRefund = hasPayStatus("refunded");
    const isExplicitPartialRefund = hasPayStatus("partially_refunded");
    if (refundedTotal > 0 || isExplicitFullRefund || isExplicitPartialRefund) {
        if (isExplicitFullRefund && refundedTotal <= 0) {
            refundedTotal = paidTotal > 0 ? paidTotal : orderTotal;
        }
        if (paidTotal < refundedTotal) {
            paidTotal = refundedTotal;
        }
        if (isExplicitPartialRefund && paidTotal <= refundedTotal && orderTotal > refundedTotal) {
            paidTotal = orderTotal;
        }
        const netPaid = Math.max(0, roundMoney(paidTotal - refundedTotal));
        const isFullRefund = isExplicitFullRefund || (paidTotal > 0 && refundedTotal >= paidTotal);
        const status = isFullRefund ? "refunded" : "partially_refunded";
        return {
            status,
            normalizedStatus: status,
            orderTotal,
            paidTotal,
            refundedTotal,
            netPaidTotal: netPaid,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: true,
            isCanceled: isCanceledOrder,
            isUnverified: false,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "",
        };
    }

    // 3. Canceled order — Storno ALWAYS takes precedence over unpaid, partial, or paid; NEVER shows QR or payment prompt
    if (isCanceledOrder) {
        const netPaid = Math.max(0, roundMoney(paidTotal - refundedTotal));
        return {
            status: "canceled",
            normalizedStatus: "canceled",
            orderTotal,
            paidTotal,
            refundedTotal,
            netPaidTotal: netPaid,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: true,
            isUnverified: false,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "",
        };
    }

    // 4. Partial payment with known positive paid amount: paidTotal > 0 and strictly less than orderTotal
    if (orderTotal > 0 && paidTotal > 0 && paidTotal < orderTotal) {
        const remainingDue = roundMoney(orderTotal - paidTotal);
        return {
            status: "partially_paid",
            normalizedStatus: "partially_paid",
            orderTotal,
            paidTotal,
            refundedTotal: 0,
            netPaidTotal: paidTotal,
            remainingDue,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: true,
            isRefunded: false,
            isCanceled: false,
            isUnverified: false,
            showPaymentPrompt: remainingDue > 0,
            showQr: remainingDue > 0,
            qrAmount: remainingDue,
            verificationError: "",
        };
    }

    // 5. Full payment or overpayment
    let fullyPaid = false;
    if (orderTotal > 0 && paidTotal >= orderTotal) {
        fullyPaid = true;
    } else if (
        orderObj.summary
        && orderObj.summary.pending_difference !== undefined
        && orderObj.summary.pending_difference !== null
        && Number.isFinite(Number(orderObj.summary.pending_difference))
        && Number(orderObj.summary.pending_difference) <= 0
        && paidTotal > 0
    ) {
        fullyPaid = true;
    } else if (hasPayStatus("captured", "paid")) {
        fullyPaid = true;
        if (paidTotal <= 0 && orderTotal > 0) {
            paidTotal = orderTotal;
        }
    } else if (hasPayStatus("authorized")) {
        const collections = Array.isArray(orderObj.payment_collections) ? orderObj.payment_collections : [];
        const hasCapturedPayment = Boolean(
            orderObj.captured === true
            || orderObj.payment_captured === true
            || collections.some((pc) => {
                if (!pc || typeof pc !== "object") return false;
                const pcStatus = String(pc.status || "").trim().toLowerCase();
                if (pcStatus === "captured" || pcStatus === "completed") return true;
                if (Number(pc.captured_amount || 0) > 0) return true;
                return Array.isArray(pc.payments) && pc.payments.some((p) => p && Boolean(p.captured_at));
            })
        );
        if (hasCapturedPayment && (orderTotal <= 0 || paidTotal >= orderTotal || paidTotal === 0)) {
            fullyPaid = true;
            if (paidTotal <= 0 && orderTotal > 0) {
                paidTotal = orderTotal;
            }
        }
    }

    if (fullyPaid) {
        const overpaidAmount = orderTotal > 0 && paidTotal > orderTotal ? roundMoney(paidTotal - orderTotal) : 0;
        const status = overpaidAmount > 0 ? "overpaid" : "paid";
        return {
            status,
            normalizedStatus: "paid",
            orderTotal,
            paidTotal,
            refundedTotal: 0,
            netPaidTotal: paidTotal,
            remainingDue: 0,
            overpaidAmount,
            isPaid: true,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: false,
            isUnverified: false,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "",
        };
    }

    // 6. Partial payment status (either root payment_status OR metadata.payment_status) WITHOUT valid positive paidTotal — NEVER fall back to full-price QR!
    const isPartialStatusWithoutAmount = hasPayStatus(
        "partially_paid",
        "partial",
        "partially_captured",
        "partially_authorized"
    );
    if (isPartialStatusWithoutAmount) {
        return {
            status: "unverified",
            normalizedStatus: "unverified",
            orderTotal,
            paidTotal: 0,
            refundedTotal: 0,
            netPaidTotal: 0,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: false,
            isUnverified: true,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "Server hlásí částečnou úhradu, ale neuvedl přesnou zaplacenou částku — zbývající doplatek nelze spolehlivě určit.",
        };
    }

    // 7. Unpaid — vyžaduje ověřenou kladnou celkovou částku (nikdy netvrdit 0 Kč a nikdy nekreslit QR bez ověřené částky!)
    if (orderTotal <= 0) {
        return {
            status: "unverified",
            normalizedStatus: "unverified",
            orderTotal: 0,
            paidTotal: 0,
            refundedTotal: 0,
            netPaidTotal: 0,
            remainingDue: 0,
            overpaidAmount: 0,
            isPaid: false,
            isPartiallyPaid: false,
            isRefunded: false,
            isCanceled: false,
            isUnverified: true,
            showPaymentPrompt: false,
            showQr: false,
            qrAmount: 0,
            verificationError: "Server nepotvrdil aktuální částku objednávky — zůstatek k úhradě nelze ověřit.",
        };
    }

    return {
        status: "unpaid",
        normalizedStatus: "unpaid",
        orderTotal,
        paidTotal: 0,
        refundedTotal: 0,
        netPaidTotal: 0,
        remainingDue: orderTotal,
        overpaidAmount: 0,
        isPaid: false,
        isPartiallyPaid: false,
        isRefunded: false,
        isCanceled: false,
        isUnverified: false,
        showPaymentPrompt: orderTotal > 0,
        showQr: orderTotal > 0,
        qrAmount: orderTotal,
        verificationError: "",
    };
}

function normalizePaymentStatus(orderObj) {
    return computeOrderPaymentState(orderObj).normalizedStatus;
}

function isOrderPaid(orderObj) {
    return computeOrderPaymentState(orderObj).isPaid;
}

function buildSpaydString(order) {
    if (!order || typeof order !== "object") return "";
    const ps = computeOrderPaymentState(order);
    if (!ps.showQr || ps.qrAmount <= 0) return "";
    const amount = formatSpaydAmount(ps.qrAmount);
    const vs = resolveOrderVs(order);
    if (!amount || !vs) return "";
    const currency = String(order.currency_code || "czk").trim().toUpperCase() || "CZK";
    const msg = ("POLARITA AKADEMIE " + vs).replace(/[*]+/g, " ").slice(0, 60);
    return (
        "SPD*1.0"
        + "*ACC:" + paymentBank.iban + "+" + paymentBank.bic
        + "*AM:" + amount
        + "*CC:" + currency
        + "*RN:" + paymentBank.holderAscii
        + "*MSG:" + msg
        + "*X-VS:" + vs
    );
}

/* QR Code encoder (Byte mode, ECC Level M, Versions 1-10, 0 external deps) */
const QR_M_SPECS = [
    null,
    { ver: 1, total: 26, ecPerBlock: 10, g1Blocks: 1, g1Data: 16, g2Blocks: 0, g2Data: 0, align: [] },
    { ver: 2, total: 44, ecPerBlock: 16, g1Blocks: 1, g1Data: 28, g2Blocks: 0, g2Data: 0, align: [6, 18] },
    { ver: 3, total: 70, ecPerBlock: 26, g1Blocks: 1, g1Data: 44, g2Blocks: 0, g2Data: 0, align: [6, 22] },
    { ver: 4, total: 100, ecPerBlock: 18, g1Blocks: 2, g1Data: 32, g2Blocks: 0, g2Data: 0, align: [6, 26] },
    { ver: 5, total: 134, ecPerBlock: 24, g1Blocks: 2, g1Data: 43, g2Blocks: 0, g2Data: 0, align: [6, 30] },
    { ver: 6, total: 172, ecPerBlock: 16, g1Blocks: 4, g1Data: 27, g2Blocks: 0, g2Data: 0, align: [6, 34] },
    { ver: 7, total: 196, ecPerBlock: 18, g1Blocks: 4, g1Data: 31, g2Blocks: 0, g2Data: 0, align: [6, 22, 38] },
    { ver: 8, total: 242, ecPerBlock: 22, g1Blocks: 2, g1Data: 38, g2Blocks: 2, g2Data: 39, align: [6, 24, 42] },
    { ver: 9, total: 292, ecPerBlock: 22, g1Blocks: 3, g1Data: 36, g2Blocks: 2, g2Data: 37, align: [6, 26, 46] },
    { ver: 10, total: 346, ecPerBlock: 26, g1Blocks: 4, g1Data: 43, g2Blocks: 1, g2Data: 44, align: [6, 28, 50] },
];

const QR_VERSION_BITS = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
};

function qrUtf8Bytes(str) {
    const out = [];
    for (let i = 0; i < str.length; i += 1) {
        let code = str.charCodeAt(i);
        if (code < 0x80) {
            out.push(code);
        } else if (code < 0x800) {
            out.push(0xC0 | (code >> 6), 0x80 | (code & 0x3F));
        } else if (code >= 0xD800 && code <= 0xDBFF && i + 1 < str.length) {
            const lo = str.charCodeAt(i + 1);
            i += 1;
            const cp = 0x10000 + (((code - 0xD800) << 10) | (lo - 0xDC00));
            out.push(0xF0 | (cp >> 18), 0x80 | ((cp >> 12) & 0x3F), 0x80 | ((cp >> 6) & 0x3F), 0x80 | (cp & 0x3F));
        } else {
            out.push(0xE0 | (code >> 12), 0x80 | ((code >> 6) & 0x3F), 0x80 | (code & 0x3F));
        }
    }
    return out;
}

function qrGfMul(a, b) {
    let res = 0;
    let x = a;
    let y = b;
    for (let i = 0; i < 8; i += 1) {
        if (y & 1) res ^= x;
        const hi = x & 0x80;
        x = (x << 1) & 0xFF;
        if (hi) x ^= 0x1D;
        y >>= 1;
    }
    return res;
}

function qrRsGenerator(degree) {
    let poly = [1];
    let root = 1;
    for (let i = 0; i < degree; i += 1) {
        const next = new Array(poly.length + 1).fill(0);
        for (let j = 0; j < poly.length; j += 1) {
            next[j] ^= poly[j];
            next[j + 1] ^= qrGfMul(poly[j], root);
        }
        poly = next;
        root = qrGfMul(root, 2);
    }
    return poly;
}

function qrRsRemainder(data, ecLen) {
    const gen = qrRsGenerator(ecLen);
    const rem = new Array(ecLen).fill(0);
    for (let i = 0; i < data.length; i += 1) {
        const factor = data[i] ^ rem.shift();
        rem.push(0);
        for (let j = 0; j < ecLen; j += 1) {
            rem[j] ^= qrGfMul(gen[j + 1], factor);
        }
    }
    return rem;
}

function qrFormatBitsM(mask) {
    const data = mask & 7; // ECC level M = 00 -> (0 << 3) | mask
    let rem = data << 10;
    for (let i = 4; i >= 0; i -= 1) {
        if (rem & (1 << (i + 10))) {
            rem ^= 0x537 << i;
        }
    }
    return ((data << 10) | rem) ^ 0x5412;
}

function qrMaskCondition(mask, r, c) {
    if (mask === 0) return ((r + c) % 2) === 0;
    if (mask === 1) return (r % 2) === 0;
    if (mask === 2) return (c % 3) === 0;
    if (mask === 3) return ((r + c) % 3) === 0;
    if (mask === 4) return ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0;
    if (mask === 5) return (((r * c) % 2) + ((r * c) % 3)) === 0;
    if (mask === 6) return ((((r * c) % 2) + ((r * c) % 3)) % 2) === 0;
    return ((((r + c) % 2) + ((r * c) % 3)) % 2) === 0;
}

function qrPenaltyScore(mat) {
    const n = mat.length;
    let score = 0;
    let dark = 0;
    for (let r = 0; r < n; r += 1) {
        let runColor = mat[r][0];
        let runLen = 1;
        for (let c = 1; c < n; c += 1) {
            if (mat[r][c] === runColor) {
                runLen += 1;
            } else {
                if (runLen >= 5) score += 3 + (runLen - 5);
                runColor = mat[r][c];
                runLen = 1;
            }
        }
        if (runLen >= 5) score += 3 + (runLen - 5);
    }
    for (let c = 0; c < n; c += 1) {
        let runColor = mat[0][c];
        let runLen = 1;
        for (let r = 1; r < n; r += 1) {
            if (mat[r][c] === runColor) {
                runLen += 1;
            } else {
                if (runLen >= 5) score += 3 + (runLen - 5);
                runColor = mat[r][c];
                runLen = 1;
            }
        }
        if (runLen >= 5) score += 3 + (runLen - 5);
    }
    for (let r = 0; r < n - 1; r += 1) {
        for (let c = 0; c < n - 1; c += 1) {
            const v = mat[r][c];
            if (v === mat[r][c + 1] && v === mat[r + 1][c] && v === mat[r + 1][c + 1]) {
                score += 3;
            }
        }
    }
    for (let r = 0; r < n; r += 1) {
        for (let c = 0; c < n; c += 1) {
            if (mat[r][c]) dark += 1;
        }
    }
    const pct = Math.abs(Math.floor((dark * 100) / (n * n)) - 50);
    score += Math.floor(pct / 5) * 10;
    return score;
}

function encodeQrMatrix(text) {
    const bytes = qrUtf8Bytes(String(text || ""));
    let spec = null;
    for (let v = 1; v < QR_M_SPECS.length; v += 1) {
        const s = QR_M_SPECS[v];
        const totalData = s.g1Blocks * s.g1Data + s.g2Blocks * s.g2Data;
        const countBits = v >= 10 ? 16 : 8;
        const neededBits = 4 + countBits + bytes.length * 8;
        if (neededBits <= totalData * 8) {
            spec = s;
            break;
        }
    }
    if (!spec) {
        throw new Error("QR payload překročil kapacitu verze 10.");
    }

    const totalData = spec.g1Blocks * spec.g1Data + spec.g2Blocks * spec.g2Data;
    const bits = [];
    const pushBits = (val, len) => {
        for (let i = len - 1; i >= 0; i -= 1) {
            bits.push((val >> i) & 1);
        }
    };
    pushBits(0b0100, 4); // Byte mode
    pushBits(bytes.length, spec.ver >= 10 ? 16 : 8);
    bytes.forEach((b) => pushBits(b, 8));
    const maxBits = totalData * 8;
    const termLen = Math.min(4, maxBits - bits.length);
    for (let i = 0; i < termLen; i += 1) bits.push(0);
    while (bits.length % 8 !== 0) bits.push(0);

    const dataCodewords = [];
    for (let i = 0; i < bits.length; i += 8) {
        let byteVal = 0;
        for (let j = 0; j < 8; j += 1) byteVal = (byteVal << 1) | bits[i + j];
        dataCodewords.push(byteVal);
    }
    let padToggle = 0;
    while (dataCodewords.length < totalData) {
        dataCodewords.push(padToggle % 2 === 0 ? 0xEC : 0x11);
        padToggle += 1;
    }

    const blocks = [];
    let offset = 0;
    for (let b = 0; b < spec.g1Blocks; b += 1) {
        const d = dataCodewords.slice(offset, offset + spec.g1Data);
        offset += spec.g1Data;
        blocks.push({ data: d, ec: qrRsRemainder(d, spec.ecPerBlock) });
    }
    for (let b = 0; b < spec.g2Blocks; b += 1) {
        const d = dataCodewords.slice(offset, offset + spec.g2Data);
        offset += spec.g2Data;
        blocks.push({ data: d, ec: qrRsRemainder(d, spec.ecPerBlock) });
    }

    const interleaved = [];
    const maxDataLen = Math.max(spec.g1Data, spec.g2Data);
    for (let i = 0; i < maxDataLen; i += 1) {
        blocks.forEach((blk) => {
            if (i < blk.data.length) interleaved.push(blk.data[i]);
        });
    }
    for (let i = 0; i < spec.ecPerBlock; i += 1) {
        blocks.forEach((blk) => {
            interleaved.push(blk.ec[i]);
        });
    }

    const size = spec.ver * 4 + 17;
    const mat = Array.from({ length: size }, () => new Array(size).fill(0));
    const isFunc = Array.from({ length: size }, () => new Array(size).fill(false));

    const setFunc = (r, c, dark) => {
        if (r >= 0 && r < size && c >= 0 && c < size) {
            mat[r][c] = dark ? 1 : 0;
            isFunc[r][c] = true;
        }
    };

    const drawFinder = (top, left) => {
        for (let dr = -1; dr <= 7; dr += 1) {
            for (let dc = -1; dc <= 7; dc += 1) {
                const r = top + dr;
                const c = left + dc;
                if (r < 0 || r >= size || c < 0 || c >= size) continue;
                const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
                const dark = inOuter && (
                    dr === 0 || dr === 6 || dc === 0 || dc === 6
                    || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)
                );
                setFunc(r, c, dark);
            }
        }
    };

    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    for (let i = 8; i < size - 8; i += 1) {
        setFunc(6, i, (i % 2) === 0);
        setFunc(i, 6, (i % 2) === 0);
    }

    const align = spec.align;
    for (let i = 0; i < align.length; i += 1) {
        for (let j = 0; j < align.length; j += 1) {
            const ar = align[i];
            const ac = align[j];
            if ((i === 0 && j === 0) || (i === 0 && j === align.length - 1) || (i === align.length - 1 && j === 0)) {
                continue;
            }
            for (let dr = -2; dr <= 2; dr += 1) {
                for (let dc = -2; dc <= 2; dc += 1) {
                    const dist = Math.max(Math.abs(dr), Math.abs(dc));
                    setFunc(ar + dr, ac + dc, dist !== 1);
                }
            }
        }
    }

    // Reserve format areas + dark module
    for (let i = 0; i <= 8; i += 1) {
        if (i !== 6) {
            setFunc(8, i, false);
            setFunc(i, 8, false);
        }
    }
    for (let i = size - 8; i < size; i += 1) {
        setFunc(8, i, false);
        setFunc(i, 8, false);
    }
    setFunc(size - 8, 8, true);

    if (spec.ver >= 7 && QR_VERSION_BITS[spec.ver]) {
        const vBits = QR_VERSION_BITS[spec.ver];
        for (let i = 0; i < 18; i += 1) {
            const bit = ((vBits >> i) & 1) === 1;
            const a = Math.floor(i / 3);
            const b = size - 11 + (i % 3);
            setFunc(a, b, bit);
            setFunc(b, a, bit);
        }
    }

    const bitStream = [];
    interleaved.forEach((cw) => {
        for (let b = 7; b >= 0; b -= 1) {
            bitStream.push((cw >> b) & 1);
        }
    });

    let bitIdx = 0;
    let upward = true;
    for (let right = size - 1; right >= 1; right -= 2) {
        if (right === 6) right = 5;
        for (let step = 0; step < size; step += 1) {
            const r = upward ? (size - 1 - step) : step;
            for (let dx = 0; dx < 2; dx += 1) {
                const c = right - dx;
                if (!isFunc[r][c]) {
                    mat[r][c] = bitIdx < bitStream.length ? bitStream[bitIdx] : 0;
                    bitIdx += 1;
                }
            }
        }
        upward = !upward;
    }

    const writeFormat = (target, mask) => {
        const fmt = qrFormatBitsM(mask);
        for (let i = 0; i <= 5; i += 1) target[8][i] = (fmt >> (14 - i)) & 1;
        target[8][7] = (fmt >> 8) & 1;
        target[8][8] = (fmt >> 7) & 1;
        target[7][8] = (fmt >> 6) & 1;
        for (let i = 9; i < 15; i += 1) target[14 - i][8] = (fmt >> (14 - i)) & 1;

        for (let i = 0; i < 8; i += 1) target[8][size - 1 - i] = (fmt >> i) & 1;
        for (let i = 8; i < 15; i += 1) target[size - 15 + i][8] = (fmt >> i) & 1;
        target[size - 8][8] = 1;
    };

    let bestMat = null;
    let bestScore = Infinity;
    for (let mask = 0; mask < 8; mask += 1) {
        const cand = mat.map((row) => row.slice());
        for (let r = 0; r < size; r += 1) {
            for (let c = 0; c < size; c += 1) {
                if (!isFunc[r][c] && qrMaskCondition(mask, r, c)) {
                    cand[r][c] ^= 1;
                }
            }
        }
        writeFormat(cand, mask);
        const s = qrPenaltyScore(cand);
        if (s < bestScore) {
            bestScore = s;
            bestMat = cand;
        }
    }
    return bestMat;
}

function createSvgNode(tag) {
    if (typeof document !== "undefined" && typeof document.createElementNS === "function") {
        return document.createElementNS("http://www.w3.org/2000/svg", tag);
    }
    return document.createElement(tag);
}

function buildQrSvgNode(spaydText, displayId) {
    const matrix = encodeQrMatrix(spaydText);
    const n = matrix.length;
    const quiet = 4;
    const full = n + quiet * 2;
    const svg = createSvgNode("svg");
    svg.setAttribute("xmlns", "http://www.w3.org/2000/svg");
    svg.setAttribute("viewBox", "0 0 " + full + " " + full);
    svg.setAttribute("width", "184");
    svg.setAttribute("height", "184");
    svg.setAttribute("class", "qr-platba-svg");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "QR Platba pro objednávku #" + displayId);
    svg.setAttribute("data-spayd", spaydText);

    const bg = createSvgNode("rect");
    bg.setAttribute("width", String(full));
    bg.setAttribute("height", String(full));
    bg.setAttribute("fill", "#ffffff");
    svg.appendChild(bg);

    const pathParts = [];
    for (let r = 0; r < n; r += 1) {
        let c = 0;
        while (c < n) {
            if (matrix[r][c]) {
                const start = c;
                while (c < n && matrix[r][c]) c += 1;
                const w = c - start;
                pathParts.push("M" + (start + quiet) + "," + (r + quiet) + "h" + w + "v1h-" + w + "z");
            } else {
                c += 1;
            }
        }
    }
    const path = createSvgNode("path");
    path.setAttribute("d", pathParts.join(""));
    path.setAttribute("fill", "#000000");
    svg.appendChild(path);
    return svg;
}

function renderQrPaymentBox(container, order) {
    const ps = computeOrderPaymentState(order);
    if (!ps.showQr || ps.qrAmount <= 0) return null;
    const spayd = buildSpaydString(order);
    if (!spayd) return null;
    const displayId = String(order.display_id || "");
    const vs = resolveOrderVs(order);
    const currencyCode = order.currency_code || "czk";
    const formattedPayable = money(ps.qrAmount, currencyCode);
    const msg = "Polarita Akademie #" + vs;

    const grid = createNode("div", "qr-platba-grid");
    grid.setAttribute("data-qr-platba", "spayd-1.0");
    grid.setAttribute("data-qr-amount", formatSpaydAmount(ps.qrAmount));

    const card = createNode("div", "qr-platba-karta");
    card.appendChild(buildQrSvgNode(spayd, displayId));
    card.appendChild(createNode("span", "qr-platba-stitek", ps.isPartiallyPaid ? "QR Doplatek" : "QR Platba"));
    grid.appendChild(card);

    const detailsWrap = createNode("div", "qr-platba-detail");
    const dl = createNode("dl", "qr-platba-udaje");
    const rows = [
        ["Příjemce", paymentBank.holder],
        ["Číslo účtu", paymentBank.account],
        ["IBAN", paymentBank.ibanFormatted],
        ["BIC (SWIFT)", paymentBank.bic],
    ];
    if (ps.isPartiallyPaid) {
        rows.push(["Celková cena objednávky", money(ps.orderTotal, currencyCode)]);
        rows.push(["Již uhrazeno", money(ps.paidTotal, currencyCode)]);
        rows.push(["Zbývá doplatit", formattedPayable]);
    } else {
        rows.push(["Částka k úhradě", formattedPayable]);
    }
    rows.push(["Variabilní symbol", vs]);
    rows.push(["Zpráva pro příjemce", msg]);
    rows.forEach(([label, val]) => {
        dl.appendChild(createNode("dt", null, label + ":"));
        dl.appendChild(createNode("dd", null, val));
    });
    detailsWrap.appendChild(dl);

    const copyRow = createNode("div", "qr-platba-kopie");
    const copyFallback = createNode("div", "qr-platba-kopie-fallback");
    copyFallback.hidden = true;
    copyFallback.setAttribute("role", "status");
    copyFallback.setAttribute("aria-live", "polite");

    const showManualCopyFallback = (label, valueToCopy) => {
        copyFallback.textContent = "";
        copyFallback.appendChild(createNode(
            "p",
            "qr-platba-kopie-zprava",
            "Automatické kopírování bylo blokováno — zkopírujte hodnotu ručně (" + label + "): " + valueToCopy
        ));
        const input = createNode("input", "qr-platba-kopie-input");
        input.type = "text";
        input.readOnly = true;
        input.setAttribute("readonly", "readonly");
        input.setAttribute("aria-label", "Hodnota pro ruční zkopírování: " + label);
        input.value = String(valueToCopy);
        copyFallback.appendChild(input);
        copyFallback.hidden = false;
        if (typeof input.focus === "function") {
            input.focus();
        }
        if (typeof input.select === "function") {
            input.select();
        }
    };

    const addCopyBtn = (label, valueToCopy) => {
        const btn = createNode("button", "btn-sekundarni btn-maly", label);
        btn.type = "button";
        btn.addEventListener("click", () => {
            if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
                try {
                    const writeResult = navigator.clipboard.writeText(valueToCopy);
                    if (writeResult && typeof writeResult.then === "function") {
                        writeResult.then(() => {
                            copyFallback.hidden = true;
                            copyFallback.textContent = "";
                            btn.textContent = "Zkopírováno ✓";
                            setTimeout(() => { btn.textContent = label; }, 1800);
                        }).catch(() => {
                            showManualCopyFallback(label, valueToCopy);
                        });
                    } else {
                        copyFallback.hidden = true;
                        copyFallback.textContent = "";
                        btn.textContent = "Zkopírováno ✓";
                        setTimeout(() => { btn.textContent = label; }, 1800);
                    }
                } catch (_err) {
                    showManualCopyFallback(label, valueToCopy);
                }
            } else {
                showManualCopyFallback(label, valueToCopy);
            }
        });
        copyRow.appendChild(btn);
    };
    addCopyBtn("Zkopírovat účet", paymentBank.account);
    addCopyBtn("Zkopírovat IBAN", paymentBank.iban);
    addCopyBtn("Zkopírovat VS", vs);
    detailsWrap.appendChild(copyRow);
    detailsWrap.appendChild(copyFallback);

    const spaydEl = createNode("div", "qr-platba-spayd", spayd);
    spaydEl.setAttribute("data-spayd-text", spayd);
    detailsWrap.appendChild(spaydEl);

    grid.appendChild(detailsWrap);
    container.appendChild(grid);
    return spayd;
}

function renderPaymentBreakdown(container, ps, currencyCode) {
    const dl = createNode("dl", "platba-rozpad");
    const rows = [
        ["Celková cena objednávky", money(ps.orderTotal, currencyCode)],
    ];
    if (ps.isPartiallyPaid) {
        rows.push(["Přijato (uhrazeno)", money(ps.paidTotal, currencyCode)]);
        rows.push(["Zbývá doplatit", money(ps.remainingDue, currencyCode)]);
    } else if (ps.isRefunded) {
        rows.push(["Přijatá částka", money(ps.paidTotal, currencyCode)]);
        rows.push(["Vráceno (refundováno)", money(ps.refundedTotal, currencyCode)]);
        rows.push(["Čistý zůstatek platby", money(ps.netPaidTotal, currencyCode)]);
    } else if (ps.status === "overpaid") {
        rows.push(["Přijatá částka", money(ps.paidTotal, currencyCode)]);
        rows.push(["Přeplatek", money(ps.overpaidAmount, currencyCode)]);
        rows.push(["Zbývá doplatit", money(0, currencyCode)]);
    } else if (ps.isPaid) {
        rows.push(["Přijatá částka", money(ps.paidTotal, currencyCode)]);
        rows.push(["Zbývá doplatit", money(0, currencyCode)]);
    }
    rows.forEach(([label, val]) => {
        dl.appendChild(createNode("dt", null, label + ":"));
        dl.appendChild(createNode("dd", null, val));
    });
    container.appendChild(dl);
}

async function retryVerifyActiveOrder() {
    const target = activeOrder || state().order || loadPersistentOrder();
    if (!target || !target.id) {
        await load();
        return;
    }
    const liveOrder = await refreshOrderStatus(target);
    receipt(liveOrder);
    if (liveOrder && liveOrder.verification_failed) {
        const err = new Error(liveOrder.verification_error || "Stav úhrady se stále nepodařilo ověřit na serveru.");
        err.transient = true;
        throw err;
    }
}

function receipt(order) {
    const ps = computeOrderPaymentState(order);
    const normalizedOrder = Object.assign({}, order, {
        payment_status: ps.normalizedStatus,
        paid_total: ps.paidTotal,
        refunded_total: ps.refundedTotal,
    });
    const paid = ps.isPaid;
    const partial = ps.isPartiallyPaid;
    const refunded = ps.isRefunded;
    const canceled = ps.isCanceled;
    const unverified = ps.isUnverified;
    activeOrder = normalizedOrder;
    if (el("kosik")) el("kosik").hidden = true;
    const currencyCode = normalizedOrder.currency_code || "czk";
    const formattedTotal = money(ps.orderTotal, currencyCode);
    const formattedPaid = money(ps.paidTotal, currencyCode);
    const formattedRemaining = money(ps.remainingDue, currencyCode);
    const formattedRefunded = money(ps.refundedTotal, currencyCode);
    const formattedNet = money(ps.netPaidTotal, currencyCode);
    const displayId = normalizedOrder.display_id !== undefined && normalizedOrder.display_id !== null && normalizedOrder.display_id !== ""
        ? normalizedOrder.display_id
        : (normalizedOrder.id || "—");

    let summary = "";
    if (unverified) {
        summary = "Číslo objednávky #" + displayId + (ps.orderTotal > 0 && !normalizedOrder.amount_unverified ? " · Celkem " + formattedTotal : "") + " · Částku ani stav úhrady se nepodařilo ověřit na serveru — neplaťte prosím opakovaně, dokud stav neověříte.";
    } else if (ps.status === "refunded") {
        summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Přijato " + formattedPaid + " · Plně vráceno (refundováno) " + formattedRefunded + " · Čistý zůstatek " + formattedNet + ".";
    } else if (ps.status === "partially_refunded") {
        summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Přijato " + formattedPaid + " · Částečně vráceno (refundováno) " + formattedRefunded + " · Čistý zůstatek " + formattedNet + ".";
    } else if (canceled) {
        summary = "Číslo objednávky #" + displayId + (ps.orderTotal > 0 ? " · Celkem " + formattedTotal : "") + " · Objednávka byla stornována (zrušena). Další platbu neodesílejte.";
    } else if (partial) {
        summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Uhrazeno " + formattedPaid + " · Zbývá doplatit " + formattedRemaining + " · Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po doplacení zbytku.";
    } else if (paid) {
        summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Úhrada potvrzena — přístupové údaje k vybraným kurzům Akademie Polarita doručujeme na uvedený e-mail.";
    } else {
        summary = "Číslo objednávky #" + displayId + " · Celkem " + formattedTotal + " · Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě.";
    }
    if (el("doklad")) {
        el("doklad").textContent = summary;
    }

    const payBanner = el("potvrzeno-stav-platby");
    if (payBanner) {
        if (unverified) {
            payBanner.className = "platba-vyzva platba-vyzva-neovereno";
            payBanner.textContent = "Stav úhrady se nepodařilo ověřit na serveru — neplaťte prosím opakovaně, dokud stav neověříte.";
        } else if (ps.status === "refunded") {
            payBanner.className = "platba-vyzva platba-vyzva-refund";
            payBanner.textContent = "Platba objednávky #" + displayId + " byla plně vrácena (refundováno " + formattedRefunded + " z přijatých " + formattedPaid + "). Novou platbu neodesílejte.";
        } else if (ps.status === "partially_refunded") {
            payBanner.className = "platba-vyzva platba-vyzva-refund";
            payBanner.textContent = "Objednávka #" + displayId + " byla částečně refundována: přijato " + formattedPaid + ", vráceno " + formattedRefunded + ", čistý zůstatek " + formattedNet + ". Refundace nevyžaduje novou platbu.";
        } else if (canceled) {
            payBanner.className = "platba-vyzva platba-vyzva-storno";
            payBanner.textContent = "Objednávka #" + displayId + " byla stornována (zrušena). Platební údaje byly skryty — další platbu prosím neodesílejte.";
        } else if (partial) {
            payBanner.className = "platba-vyzva platba-vyzva-castecne";
            payBanner.textContent = "Evidujeme částečnou úhradu " + formattedPaid + " z celkových " + formattedTotal + ". Zbývá doplatit " + formattedRemaining + ".";
        } else if (ps.status === "overpaid") {
            payBanner.className = "platba-vyzva platba-vyzva-uhrazeno";
            payBanner.textContent = "Platbu jsme přijali. Objednávka #" + displayId + " je plně uhrazena (přijato " + formattedPaid + ", přeplatek " + money(ps.overpaidAmount, currencyCode) + "). Další platbu neodesílejte.";
        } else if (paid) {
            payBanner.className = "platba-vyzva platba-vyzva-uhrazeno";
            payBanner.textContent = "Platbu jsme přijali. Objednávka #" + displayId + " je plně uhrazena (" + formattedTotal + ").";
        } else {
            payBanner.className = "platba-vyzva";
            payBanner.textContent = "Objednávka je přijata. Zbývá zaplatit " + formattedTotal + ".";
        }
    }

    const detailBox = el("potvrzeno-detail");
    if (detailBox) {
        detailBox.textContent = "";
        const items = Array.isArray(normalizedOrder.items) ? normalizedOrder.items : [];
        const courseSummary = items.length
            ? items.map((item) => item.title + (item.sku ? " (" + item.sku + ")" : "") + " · " + (item.quantity || 1) + " ks").join("; ")
            : "Vybraný kurz Akademie Polarita";
        const pCourse = createNode("p", null, "");
        pCourse.appendChild(createNode("strong", null, "Zvolený kurz: "));
        pCourse.appendChild(createNode("span", null, courseSummary));
        detailBox.appendChild(pCourse);

        if (normalizedOrder.name) {
            const pName = createNode("p", null, "");
            pName.appendChild(createNode("strong", null, "Účastník: "));
            pName.appendChild(createNode("span", null, normalizedOrder.name));
            detailBox.appendChild(pName);
        }

        const pEmail = createNode("p", null, "");
        pEmail.appendChild(createNode("strong", null, "E-mail pro doručení přístupu: "));
        pEmail.appendChild(createNode("span", null, normalizedOrder.email || "uvedený v objednávce"));
        detailBox.appendChild(pEmail);

        const pTotal = createNode("p", null, "");
        if (unverified) {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a stav ověření: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · stav úhrady nebyl ověřen na serveru"));
        } else if (ps.status === "refunded") {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a finanční stav: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · celkem " + formattedTotal + " · přijato " + formattedPaid + " · vráceno " + formattedRefunded + " · zůstatek " + formattedNet));
        } else if (ps.status === "partially_refunded") {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a finanční stav: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · celkem " + formattedTotal + " · přijato " + formattedPaid + " · vráceno " + formattedRefunded + " · čistý zůstatek " + formattedNet));
        } else if (canceled) {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a stav: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · stornováno (zrušeno)" + (ps.paidTotal > 0 ? " · evidována platba " + formattedPaid + " k vyrovnání" : "")));
        } else if (partial) {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a zbývající doplatek: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · celkem " + formattedTotal + " · uhrazeno " + formattedPaid + " · zbývá doplatit " + formattedRemaining));
        } else if (paid) {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a stav úhrady: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · " + formattedTotal + (ps.overpaidAmount > 0 ? " (uhrazeno, přeplatek " + money(ps.overpaidAmount, currencyCode) + ")" : " (uhrazeno)")));
        } else {
            pTotal.appendChild(createNode("strong", null, "Číslo objednávky a částka k úhradě: "));
            pTotal.appendChild(createNode("span", null, "#" + displayId + " · " + formattedTotal + " (čeká na úhradu)"));
        }
        detailBox.appendChild(pTotal);

        if (partial || refunded || ps.status === "overpaid") {
            renderPaymentBreakdown(detailBox, ps, currencyCode);
        }
    }

    const payBox = el("potvrzeno-platba");
    if (payBox) {
        payBox.textContent = "";
        const resolvedPayVs = resolveOrderVs(normalizedOrder);
        const blockUnverifiedPayment = unverified || (
            !paid && !refunded && !canceled && (
                !ps.showQr
                || ps.qrAmount <= 0
                || !resolvedPayVs
                || normalizedOrder.vs_server_verified === false
            )
        );
        if (blockUnverifiedPayment) {
            payBox.hidden = false;
            const warnBox = createNode("div", "platba-neovereno-box");
            warnBox.setAttribute("data-verification-state", "unverified");
            warnBox.appendChild(createNode(
                "p",
                null,
                "Částku, variabilní symbol nebo stav úhrady se nepodařilo ověřit na serveru — platbu prosím neodesílejte, dokud stav neověříte."
            ));
            warnBox.appendChild(createNode(
                "p",
                null,
                "QR kód a ruční platební údaje jsou z bezpečnostních důvodů skryty. (" + (ps.verificationError || "Chybí serverové potvrzení částky nebo variabilního symbolu.") + ")"
            ));
            warnBox.appendChild(createNode(
                "p",
                null,
                "Podpora Polarita: " + supportEmail + " · tel. " + supportPhone
            ));
            const actionRow = createNode("div", "platba-neovereno-akce");
            const retryBtn = createNode("button", null, "Znovu ověřit stav platby");
            retryBtn.id = "znovu-overit-platbu";
            retryBtn.type = "button";
            retryBtn.addEventListener("click", () => perform(retryVerifyActiveOrder, {
                pendingText: "Ověřuji stav platby na serveru…",
                doneText: "Stav platby byl úspěšně ověřen na serveru.",
                triggerBtn: retryBtn,
                triggerBusyLabel: "Ověřuji stav platby…",
            }));
            actionRow.appendChild(retryBtn);
            warnBox.appendChild(actionRow);
            payBox.appendChild(warnBox);
        } else if (paid || refunded || canceled || !ps.showQr) {
            payBox.hidden = true;
        } else {
            payBox.hidden = false;
            const heading = createNode("p", null, "");
            heading.appendChild(createNode("strong", null, partial ? "QR Platba a bankovní převod — doplatek zbývající částky" : "QR Platba a bankovní převod"));
            payBox.appendChild(heading);

            const paymentVs = resolvedPayVs;
            if (partial) {
                payBox.appendChild(createNode(
                    "p",
                    null,
                    "K objednávce #" + displayId + " (celkem " + formattedTotal + ") již evidujeme částečnou úhradu " + formattedPaid + ". Doplaťte prosím pouze zbývající částku " + formattedRemaining + " naskenováním QR kódu nebo bankovním převodem na účet " + paymentBank.account + " (IBAN " + paymentBank.ibanFormatted + ") pod variabilním symbolem " + paymentVs + "."
                ));
            } else {
                payBox.appendChild(createNode(
                    "p",
                    null,
                    "Objednávka #" + displayId + " zatím není uhrazena. Uhraďte částku " + formattedTotal + " naskenováním QR kódu v mobilním bankovnictví nebo bankovním převodem na účet " + paymentBank.account + " (IBAN " + paymentBank.ibanFormatted + ") a uveďte variabilní symbol " + paymentVs + " (číslo objednávky)."
                ));
            }
            renderQrPaymentBox(payBox, normalizedOrder);
            payBox.appendChild(createNode(
                "p",
                null,
                "Ověření stavu: stav úhrady i zápisu do Akademie Polarita kdykoli ověříte pod číslem objednávky #" + displayId + " na " + supportEmail + " nebo telefonu " + supportPhone + ". Opakované načtení této stránky ani opakované potvrzení platby nevytvoří duplicitní objednávku ani dvojí zápis."
            ));
        }
    }

    const stepsList = el("potvrzeno-kroky");
    if (stepsList) {
        stepsList.textContent = "";
        const primaryCourseName = (Array.isArray(normalizedOrder.items) && normalizedOrder.items[0] && normalizedOrder.items[0].title)
            ? normalizedOrder.items[0].title
            : "Akademie Polarita";
        const step1Body = unverified
            ? "Objednávka #" + displayId + " je evidována, aktuální stav úhrady nebyl ze serveru ověřen."
            : (refunded
                ? "Objednávka #" + displayId + " — přijato " + formattedPaid + ", vráceno (refundováno) " + formattedRefunded + ", čistý zůstatek " + formattedNet + "."
                : (canceled
                    ? "Objednávka #" + displayId + " byla stornována (zrušena) a nevyžaduje žádnou úhradu."
                    : (partial
                        ? "„Částečně uhrazeno " + formattedPaid + " z " + formattedTotal + ". Zbývá doplatit " + formattedRemaining + ".“ Objednávka #" + displayId + " čeká na doplacení zbývající částky."
                        : (paid
                            ? "Objednávka #" + displayId + ", zvolený kurz i e-mail účastníka jsou uloženy."
                            : "„Objednávka je přijata. Zbývá zaplatit " + formattedTotal + ".“ Objednávka #" + displayId + ", zvolený kurz i e-mail účastníka jsou uloženy."))));
        const step2Body = unverified
            ? "Klikněte výše na „Znovu ověřit stav platby“ — neplaťte prosím opakovaně, dokud server stav nepotvrdí."
            : (refunded
                ? "Refundace (" + formattedRefunded + ") byla zaznamenána. Novou platbu neodesílejte; v případě dotazů kontaktujte podporu."
                : (canceled
                    ? "Objednávka je stornována — platbu neodesílejte. Pokud jste platbu již odeslali, kontaktujte podporu pro vyrovnání / vrácení."
                    : (partial
                        ? "Zatím evidujeme částečnou platbu " + formattedPaid + ". Po připsání doplatku " + formattedRemaining + " systém provede jediný zápis bez duplicity."
                        : (paid
                            ? "„Platbu jsme přijali (" + formattedPaid + "). Přístup zašleme na váš e-mail.“ Objednávka #" + displayId + " je plně uhrazena — další platbu neodesílejte. Systém provede jediný zápis bez duplicity."
                            : "„Platbu jsme přijali. Přístup zašleme na váš e-mail.“ Po spárování platby s číslem objednávky #" + displayId + " systém provede jediný zápis bez duplicity."))));
        const steps = [
            {
                title: (paid || refunded || canceled) ? "1. Objednávka přijata (dokončeno)" : "1. Objednávka přijata (aktuální stav)",
                body: step1Body,
                cls: (paid || refunded || canceled) ? "stav-krok" : "stav-krok stav-krok-aktivni",
                current: !paid && !refunded && !canceled,
            },
            {
                title: paid ? "2. Úhrada potvrzena (aktuální stav)" : (refunded ? "2. Úhrada a refundace (aktuální stav)" : (canceled ? "2. Objednávka stornována (aktuální stav)" : "2. Úhrada potvrzena")),
                body: step2Body,
                cls: (paid || refunded || canceled) ? "stav-krok stav-krok-aktivni" : "stav-krok",
                current: paid || refunded || canceled,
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

async function ensureCatalogConfig() {
    if (config && config.publishable && config.region_id) {
        return config;
    }
    const response = await fetch("./katalog.json", { credentials: "omit", cache: "no-store" });
    if (!response.ok) {
        const err = new Error("Katalog zatím není dostupný.");
        err.status = response.status;
        err.transient = true;
        throw err;
    }
    const loaded = await response.json();
    if (!loaded || !loaded.publishable || !loaded.region_id) {
        throw new Error("Chybí konfigurace katalogu.");
    }
    config = loaded;
    return config;
}

function extractVerifiedRemoteTotal(remote) {
    if (!remote || typeof remote !== "object") return null;
    const directCandidates = [
        remote.total,
        remote.summary && remote.summary.current_order_total,
    ];
    for (let i = 0; i < directCandidates.length; i += 1) {
        const raw = directCandidates[i];
        if (raw === undefined || raw === null || raw === "") continue;
        const num = Number(raw);
        if (Number.isFinite(num) && num > 0) {
            return roundMoney(num);
        }
    }
    return null;
}

function extractVerifiedRemoteCurrency(remote) {
    if (!remote || typeof remote !== "object") return "";
    const raw = remote.currency_code;
    if (typeof raw !== "string") return "";
    const clean = raw.trim().toLowerCase();
    return /^[a-z]{3}$/.test(clean) ? clean : "";
}

function mergeOrderSnapshot(baseOrder, remoteOrder) {
    const base = baseOrder && typeof baseOrder === "object" ? baseOrder : {};
    const remote = remoteOrder && typeof remoteOrder === "object" ? remoteOrder : {};
    const remoteItems = Array.isArray(remote.items) && remote.items.length
        ? remote.items.map((item) => ({
            title: item.title || (item.product_title || "Kurz Akademie Polarita"),
            sku: item.variant_sku || (item.variant && item.variant.sku) || "",
            quantity: Number(item.quantity || 1),
            unit_price: item.unit_price,
        }))
        : null;
    const remoteMeta = remote.metadata && typeof remote.metadata === "object" ? Object.assign({}, remote.metadata) : {};
    const mergedOrderStatus = String(remote.status || base.status || "").trim();
    const verifiedRemoteTotal = extractVerifiedRemoteTotal(remote);
    const verifiedRemoteCurrency = extractVerifiedRemoteCurrency(remote);

    // Nikdy nepřebírej starou celkovou částku ani měnu ani staré metadata.vs z localStorage,
    // pokud je živá serverová odpověď nepotvrdila!
    const remoteCheckObj = Object.assign({}, remote, {
        status: mergedOrderStatus || undefined,
        total: verifiedRemoteTotal !== null ? verifiedRemoteTotal : undefined,
        currency_code: verifiedRemoteCurrency || undefined,
        verification_failed: false,
        verification_error: "",
        live_verified: true,
        metadata: Object.keys(remoteMeta).length ? remoteMeta : undefined,
    });
    const ps = computeOrderPaymentState(remoteCheckObj);
    const settledWithoutPayment = ps.isCanceled || ps.isRefunded || ps.isPaid;
    const missingRemoteTotal = !settledWithoutPayment && verifiedRemoteTotal === null;
    const missingRemoteCurrency = !settledWithoutPayment && !verifiedRemoteCurrency;

    if (missingRemoteTotal || missingRemoteCurrency) {
        const reasonParts = [];
        if (missingRemoteTotal) reasonParts.push("aktuální celkovou částku / zůstatek");
        if (missingRemoteCurrency) reasonParts.push("měnu objednávky");
        const missingMsg = "Server nepotvrdil " + reasonParts.join(" ani ") + " — platbu nelze zobrazit, ověřte prosím stav znovu.";
        return {
            id: remote.id || base.id || "",
            cart_id: base.cart_id || "",
            display_id: remote.display_id !== undefined && remote.display_id !== null ? remote.display_id : base.display_id,
            status: mergedOrderStatus || undefined,
            total: verifiedRemoteTotal !== null ? verifiedRemoteTotal : undefined,
            currency_code: verifiedRemoteCurrency || undefined,
            email: (isValidBuyerEmail(base.email) ? base.email : "") || (isValidBuyerEmail(remote.email) ? remote.email : ""),
            name: base.name || "",
            items: remoteItems || (Array.isArray(base.items) ? base.items : []),
            payment_status: "unverified",
            raw_payment_status: remote.payment_status || base.raw_payment_status || "unverified",
            paid_total: ps.paidTotal,
            refunded_total: ps.refundedTotal,
            remaining_due: undefined,
            amount_unverified: missingRemoteTotal,
            currency_unverified: missingRemoteCurrency,
            live_verified: false,
            verification_failed: true,
            verification_error: missingMsg,
            vs: undefined,
            variable_symbol: undefined,
            vs_source: undefined,
            vs_server_verified: false,
            metadata: Object.keys(remoteMeta).length ? remoteMeta : undefined,
        };
    }

    const remoteVs = extractBackendVs(remoteCheckObj);
    return {
        id: remote.id || base.id || "",
        cart_id: base.cart_id || "",
        display_id: remote.display_id !== undefined && remote.display_id !== null ? remote.display_id : base.display_id,
        status: mergedOrderStatus || undefined,
        total: verifiedRemoteTotal !== null ? verifiedRemoteTotal : (settledWithoutPayment ? base.total : undefined),
        currency_code: verifiedRemoteCurrency || (settledWithoutPayment ? (base.currency_code || "czk") : undefined),
        email: (isValidBuyerEmail(base.email) ? base.email : "") || (isValidBuyerEmail(remote.email) ? remote.email : ""),
        name: base.name || "",
        items: remoteItems || (Array.isArray(base.items) ? base.items : []),
        payment_status: ps.normalizedStatus,
        raw_payment_status: remote.payment_status || base.raw_payment_status || ps.normalizedStatus,
        paid_total: ps.paidTotal,
        refunded_total: ps.refundedTotal,
        remaining_due: ps.remainingDue,
        amount_unverified: false,
        currency_unverified: false,
        live_verified: !ps.isUnverified,
        verification_failed: ps.isUnverified,
        verification_error: ps.isUnverified ? ps.verificationError : "",
        vs: remoteVs || undefined,
        variable_symbol: remoteVs || undefined,
        vs_source: undefined,
        vs_server_verified: false,
        metadata: Object.keys(remoteMeta).length ? remoteMeta : undefined,
    };
}

async function refreshOrderStatus(orderRef) {
    if (!orderRef || typeof orderRef !== "object") return orderRef;
    const baseState = computeOrderPaymentState(orderRef);
    const normalizedLocal = Object.assign({}, orderRef, {
        payment_status: baseState.normalizedStatus,
        paid_total: baseState.paidTotal,
        refunded_total: baseState.refundedTotal,
    });
    if (!normalizedLocal.id) {
        return Object.assign({}, normalizedLocal, {
            payment_status: "unverified",
            live_verified: false,
            verification_failed: true,
            verification_error: "Objednávce chybí serverový identifikátor — nelze ověřit aktuální stav na serveru.",
            verification_status_code: 0,
        });
    }
    if (!config || !config.publishable) {
        try {
            await ensureCatalogConfig();
        } catch (cfgErr) {
            return Object.assign({}, normalizedLocal, {
                payment_status: "unverified",
                live_verified: false,
                verification_failed: true,
                verification_error: (cfgErr && cfgErr.message) || "Katalog ani stav objednávky se nepodařilo ověřit na serveru.",
                verification_status_code: (cfgErr && cfgErr.status) || 0,
            });
        }
    }
    const t0 = nowMs();
    try {
        const fields = new URLSearchParams({
            fields: "id,display_id,email,total,currency_code,payment_status,status,metadata,summary,*payment_collections,*payment_collections.payments,*payment_collections.payments.refunds,items.title,items.variant_sku,items.quantity,items.unit_price",
        });
        const data = await store("orders/" + encodeURIComponent(normalizedLocal.id) + "?" + fields);
        recordShopMetric("orderRefreshMs", nowMs() - t0);
        const remoteOrder = data && (data.order || data);
        if (!remoteOrder || typeof remoteOrder !== "object") {
            return Object.assign({}, normalizedLocal, {
                payment_status: "unverified",
                live_verified: false,
                verification_failed: true,
                verification_error: "Server vrátil neúplnou odpověď pro objednávku.",
                verification_status_code: 0,
            });
        }
        let merged = mergeOrderSnapshot(normalizedLocal, remoteOrder);
        if (!merged.verification_failed && !computeOrderPaymentState(merged).isCanceled) {
            merged = await ensureServerAuthoritativeVs(merged);
        }
        if (!merged.verification_failed) {
            const currentSession = state();
            if (currentSession.order && (
                (currentSession.order.id && currentSession.order.id === merged.id)
                || (String(currentSession.order.display_id || "") === String(merged.display_id || ""))
            )) {
                save(Object.assign({}, currentSession, { order: merged }));
            }
            const persisted = loadPersistentOrder();
            if (persisted && (
                (persisted.id && persisted.id === merged.id)
                || (String(persisted.display_id || "") === String(merged.display_id || ""))
            )) {
                savePersistentOrder(merged);
            }
        }
        return merged;
    } catch (err) {
        recordShopMetric("orderRefreshMs", nowMs() - t0);
        return Object.assign({}, normalizedLocal, {
            payment_status: "unverified",
            live_verified: false,
            verification_failed: true,
            verification_error: (err && err.message) || "Server je dočasně nedostupný.",
            verification_status_code: (err && err.status) || 0,
        });
    }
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
    const cartId = state().cart;

    const t0 = nowMs();
    let result;
    try {
        result = await store("carts/" + cartId + "/complete", {});
    } catch (err) {
        recordShopMetric("orderCompleteMs", nowMs() - t0);
        if (isCartCompletedConflictError(err)) {
            guideUserToOrderLookupAfterConflict(snapshotEmail);
            const conflictErr = new Error(
                "Objednávka pro tento košík již mohla být vytvořena (košík byl dokončen). Zkontrolujte svůj e-mail nebo objednávku dohledejte níže — neodesílejte prosím košík podruhé."
            );
            conflictErr.status = Number(err && err.status) || 409;
            conflictErr.cartCompletedConflict = true;
            conflictErr.validation = true;
            throw conflictErr;
        }
        throw err;
    }
    recordShopMetric("orderCompleteMs", nowMs() - t0);
    if (result.type !== "order") {
        throw new Error(result.error && result.error.message ? result.error.message : "Obchod zatím nepotvrdil dokončení objednávky.");
    }
    const rawOrder = result.order || {};
    let order = mergeOrderSnapshot({
        cart_id: cartId || "",
        email: snapshotEmail,
        name: snapshotName,
        items: snapshotItems,
    }, rawOrder);
    if (!order.id) {
        order = Object.assign({}, order, {
            payment_status: "unverified",
            live_verified: false,
            verification_failed: true,
            vs_allocation_failed: true,
            verification_error: "Server nevrátil platný identifikátor objednávky — QR kód je skryt, ověřte prosím stav objednávky.",
        });
    } else if (order.payment_status !== "paid") {
        order = await refreshOrderStatus(order);
    } else {
        order = await ensureServerAuthoritativeVs(order);
    }
    const postState = computeOrderPaymentState(order);
    if (postState.showQr && (!extractBackendVs(order) || order.vs_server_verified !== true)) {
        order = Object.assign({}, order, {
            payment_status: "unverified",
            live_verified: false,
            verification_failed: true,
            vs_allocation_failed: true,
            vs_server_verified: false,
            verification_error: "Server nepotvrdil autoritativní variabilní symbol objednávky — QR kód je skryt.",
        });
    }
    if (!order.verification_failed) {
        save({ order });
        savePersistentOrder(order);
    } else {
        const cleanSnapshot = Object.assign({}, order, {
            live_verified: false,
            vs_server_verified: false,
            verification_failed: false,
            verification_error: "",
        });
        save({ order: cleanSnapshot });
        savePersistentOrder(cleanSnapshot);
    }
    cart = null;
    clearContactFields(false);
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
    const cartPriceAvailable = hasValidPrice(cart.total) && cart.items.every((item) => hasValidPrice(item.unit_price));
    summaryBox.appendChild(createNode("p", null, "Konečná cena: " + (cartPriceAvailable ? money(cart.total, cart.currency_code) : "Cena nedostupná")));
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
        syncEuCrossDomainLinks();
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

    const cartHasAllPrices = hasValidPrice(cart.total) && cart.items.every((item) => hasValidPrice(item.unit_price));
    el("celkem").textContent = cartHasAllPrices ? money(cart.total, cart.currency_code) : "Cena nedostupná";
    const submitBtn = el("odeslat");
    if (submitBtn) {
        submitBtn.disabled = !cartHasAllPrices;
    }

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
    syncEuCrossDomainLinks();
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
    const tSync = nowMs();
    try {
        loadedCart = await readCurrentCart();
        recordShopMetric("cartSyncMs", nowMs() - tSync);
    } catch (err) {
        recordShopMetric("cartSyncMs", nowMs() - tSync);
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
        const tCartCreate = nowMs();
        let result;
        try {
            result = await store("carts", cartPayload);
        } finally {
            recordShopMetric("cartCreateMs", nowMs() - tCartCreate);
        }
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

    const tCatalog = nowMs();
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
    recordShopMetric("catalogLoadMs", nowMs() - tCatalog);
    catalog = sortProducts(Array.isArray(data.products) ? data.products : []);
    renderCatalog();
    renderPersistentOrderBanner();

    if (selection.orderId) {
        const fetched = await refreshOrderStatus({ id: selection.orderId });
        if (fetched && fetched.verification_failed) {
            receipt(fetched);
            return;
        }
        if (fetched && fetched.display_id !== undefined && fetched.display_id !== null) {
            save({ order: fetched });
            savePersistentOrder(fetched);
            receipt(fetched);
            return;
        }
    }

    if (state().order) {
        const initialOrder = state().order;
        if (initialOrder.id) {
            const liveOrder = await refreshOrderStatus(initialOrder);
            if (liveOrder && !liveOrder.verification_failed) {
                save(Object.assign({}, state(), { order: liveOrder }));
                savePersistentOrder(liveOrder);
            }
            receipt(liveOrder || Object.assign({}, initialOrder, {
                payment_status: "unverified",
                live_verified: false,
                verification_failed: true,
            }));
        } else {
            const unverifiedLocal = Object.assign({}, initialOrder, {
                payment_status: "unverified",
                live_verified: false,
                verification_failed: true,
                verification_error: "Uložená objednávka nemá serverový identifikátor pro živé ověření stavu platby.",
            });
            receipt(unverifiedLocal);
        }
        return;
    }

    const persisted = loadPersistentOrder();
    if (persisted && persisted.id) {
        const refreshedPersisted = await refreshOrderStatus(persisted);
        if (refreshedPersisted && !refreshedPersisted.verification_failed) {
            savePersistentOrder(refreshedPersisted);
            renderPersistentOrderBanner();
        }
    }
    if (selection.cartId && !state().cart) {
        save(Object.assign({}, state(), { cart: selection.cartId, order: undefined }));
    }
    await syncCart();
    await applyQuerySelection();
    if (selection.cartId) {
        stripPridatQueryParam(highlightedSku);
    }
}

function clearCheckoutMessages() {
    const errBox = el("odeslat-chyba");
    const statusBox = el("odeslat-stav");
    const retryBox = el("odeslat-opakovat-box");
    if (errBox) {
        errBox.textContent = "";
        errBox.hidden = true;
    }
    if (statusBox) {
        statusBox.textContent = "";
        statusBox.hidden = true;
    }
    if (retryBox) {
        retryBox.hidden = true;
    }
}

async function checkout() {
    clearCheckoutMessages();
    if (!state().cart) {
        const err = new Error("Košík je prázdný. Nejprve přidejte alespoň jeden kurz.");
        err.validation = true;
        throw err;
    }
    if (cart && (!hasValidPrice(cart.total) || (Array.isArray(cart.items) && cart.items.some((item) => !hasValidPrice(item.unit_price))))) {
        const err = new Error("Cena vybrané položky je momentálně nedostupná — objednávku nelze odeslat za 0 Kč. Obnovte prosím stránku.");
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
        if (isCartCompletedConflictError(err)) {
            guideUserToOrderLookupAfterConflict(email);
            const conflictErr = new Error(
                "Objednávka pro tento košík již mohla být vytvořena (košík byl dokončen). Zkontrolujte svůj e-mail nebo objednávku dohledejte níže."
            );
            conflictErr.status = Number(err && err.status) || 409;
            conflictErr.cartCompletedConflict = true;
            conflictErr.validation = true;
            throw conflictErr;
        }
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
        const merged = Object.assign({}, saved, rawEmail ? { email: rawEmail } : {}, { live_verified: false });
        const renderLookupResult = (orderData) => {
            renderSupportPanel(outBox, orderData);
            const ps = computeOrderPaymentState(orderData);
            if (
                ps.isUnverified
                || orderData.live_verified !== true
                || orderData.vs_allocation_failed === true
                || orderData.vs_collision === true
                || (!ps.isCanceled && !ps.isRefunded && !ps.isPaid && (orderData.vs_server_verified !== true || !resolveOrderVs(orderData)))
            ) {
                const detailMsg = ps.verificationError
                    ? " (" + ps.verificationError + ")"
                    : "";
                const warn = createNode(
                    "p",
                    null,
                    "Částku, variabilní symbol nebo stav úhrady se nepodařilo živě ověřit na serveru — QR kód i ruční platební údaje jsou skryty, neplaťte prosím opakovaně, dokud stav neověříte." + detailMsg
                );
                outBox.appendChild(warn);
                const retryLookupBtn = createNode("button", "btn-sekundarni btn-maly", "Znovu ověřit stav platby");
                if (!el("znovu-overit-platbu")) {
                    retryLookupBtn.id = "znovu-overit-platbu";
                }
                retryLookupBtn.type = "button";
                retryLookupBtn.addEventListener("click", () => {
                    refreshOrderStatus(merged).then((liveOrder) => {
                        renderLookupResult(Object.assign({}, liveOrder, rawEmail ? { email: rawEmail } : {}));
                    }).catch(() => {
                        renderLookupResult(Object.assign({}, merged, {
                            payment_status: "unverified",
                            live_verified: false,
                            verification_failed: true,
                        }));
                    });
                });
                outBox.appendChild(retryLookupBtn);
            } else if (ps.isCanceled) {
                outBox.appendChild(createNode(
                    "p",
                    null,
                    "Objednávka #" + orderData.display_id + " byla stornována (zrušena). Platební údaje a QR kód jsou skryty — novou platbu neodesílejte."
                ));
            } else if (ps.isRefunded) {
                outBox.appendChild(createNode(
                    "p",
                    null,
                    "Objednávka #" + orderData.display_id + " eviduje refundaci (" + money(ps.refundedTotal, orderData.currency_code) + " z přijatých " + money(ps.paidTotal, orderData.currency_code) + "). Novou platbu neodesílejte."
                ));
            } else if (ps.isPaid) {
                outBox.appendChild(createNode(
                    "p",
                    null,
                    "Úhrada objednávky #" + orderData.display_id + " je již potvrzena — další platbu neodesílejte."
                ));
            } else if (ps.showQr && ps.qrAmount > 0 && orderData.live_verified === true && orderData.vs_server_verified === true) {
                renderQrPaymentBox(outBox, orderData);
            }
        };
        renderSupportPanel(outBox, merged);
        if (merged.id) {
            outBox.appendChild(createNode("p", null, "Ověřuji aktuální stav objednávky na serveru…"));
            return refreshOrderStatus(merged).then((liveOrder) => {
                renderLookupResult(Object.assign({}, liveOrder || merged, rawEmail ? { email: rawEmail } : {}));
            }).catch(() => {
                renderLookupResult(Object.assign({}, merged, {
                    payment_status: "unverified",
                    live_verified: false,
                    verification_failed: true,
                }));
            });
        }
        renderLookupResult(Object.assign({}, merged, {
            payment_status: "unverified",
            live_verified: false,
            verification_failed: true,
            verification_error: "Uložený doklad nemá serverový identifikátor pro živé ověření stavu platby.",
        }));
        return;
    }
    renderSupportPanel(outBox, {
        display_id: rawId,
        email: rawEmail,
        items: [],
    });
}

async function startNewPurchase() {
    try {
        if (typeof sessionStorage !== "undefined" && typeof sessionStorage.removeItem === "function") {
            sessionStorage.removeItem(cartStorageName);
        }
    } catch (_err) {
        // Ignore storage errors.
    }
    save({});
    clearPersistentOrder();
    activeOrder = null;
    cart = null;
    highlightedSku = "";
    lastFailedAction = null;
    clearContactFields(true);
    clearCheckoutMessages();
    stripOrderAndSelectionUrlParams();

    [
        "potvrzeno-stav-platby",
        "doklad",
        "potvrzeno-detail",
        "potvrzeno-platba",
        "potvrzeno-kroky",
        "znovu-poslat-panel",
        "posledni-objednavka-box",
        "dohledat-vysledek",
        "kosik-polozky",
        "kosik-souhrn",
        "kosik-vice-mist",
    ].forEach((id) => {
        const node = el(id);
        if (node) node.textContent = "";
    });
    ["potvrzeno", "znovu-poslat-panel", "posledni-objednavka-box", "dohledat-vysledek", "kosik", "kosik-souhrn", "kosik-vice-mist"].forEach((id) => {
        const node = el(id);
        if (node) node.hidden = true;
    });

    renderCart();
    renderPersistentOrderBanner();
    await load();
}

async function perform(action, options) {
    if (busy) return;
    const opts = options || {};
    busy = true;
    const buttons = document.querySelectorAll("button");
    buttons.forEach((b) => { b.disabled = true; });
    const opakovatBtn = el("opakovat");
    if (opakovatBtn) opakovatBtn.hidden = true;
    const pendingText = opts.pendingText || "Načítám katalog kurzů…";
    if (el("stav")) el("stav").textContent = pendingText;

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
    if (opts.retryContainer) {
        opts.retryContainer.textContent = "";
        opts.retryContainer.hidden = true;
    }
    if (opts.retryBoxEl) {
        opts.retryBoxEl.hidden = true;
    }

    try {
        await action();
        lastFailedAction = null;
        const resolvedDoneText = typeof opts.doneText === "function" ? opts.doneText() : (opts.doneText || "");
        if (el("stav")) el("stav").textContent = resolvedDoneText;
        if (opts.statusEl) {
            opts.statusEl.textContent = "";
            opts.statusEl.hidden = true;
        }
    } catch (error) {
        const message = (error && error.message) || "Nastala chyba při komunikaci s obchodem.";
        if (el("stav")) el("stav").textContent = message;
        if (opts.errorEl) {
            opts.errorEl.textContent = message;
            opts.errorEl.hidden = false;
        }
        if (opts.statusEl) {
            opts.statusEl.textContent = "";
            opts.statusEl.hidden = true;
        }
        if (!(error && error.validation)) {
            lastFailedAction = { action, options: opts };
            if (opakovatBtn) {
                opakovatBtn.textContent = opts.retryLabel || "Zkusit znovu";
                opakovatBtn.hidden = false;
            }
            if (opts.retryContainer) {
                opts.retryContainer.textContent = "";
                const retryBtn = createNode("button", "btn-sekundarni btn-maly", opts.retryLabel || "Zkusit znovu");
                retryBtn.type = "button";
                retryBtn.addEventListener("click", () => perform(action, opts));
                opts.retryContainer.appendChild(retryBtn);
                opts.retryContainer.hidden = false;
            }
            if (opts.retryBoxEl) {
                opts.retryBoxEl.hidden = false;
            }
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

    const checkoutOptions = {
        pendingText: "Dokončuji objednávku…",
        doneText: () => {
            if (!activeOrder) return "Objednávka byla přijata.";
            const ps = computeOrderPaymentState(activeOrder);
            if (ps.isUnverified) return "Objednávka byla přijata, stav úhrady se nepodařilo ověřit na serveru.";
            if (ps.isCanceled) return "Objednávka je stornována.";
            if (ps.isPaid) return "Objednávka byla přijata a úhrada je potvrzena.";
            if (ps.isPartiallyPaid) return "Objednávka byla přijata — zkontrolujte zbývající doplatek níže.";
            return "Objednávka byla přijata — zkontrolujte pokyny k platbě níže.";
        },
        triggerBtn: el("odeslat"),
        triggerBusyLabel: "Dokončuji objednávku…",
        statusEl: el("odeslat-stav"),
        errorEl: el("odeslat-chyba"),
        retryBoxEl: el("odeslat-opakovat-box"),
        retryLabel: "Zkusit znovu",
    };
    el("odeslat").onclick = () => perform(checkout, checkoutOptions);
    const checkoutRetryBtn = el("odeslat-znovu");
    if (checkoutRetryBtn) {
        checkoutRetryBtn.onclick = () => perform(checkout, checkoutOptions);
    }
    el("novy").onclick = () => perform(startNewPurchase, { pendingText: "Připravuji nový nákup…" });
    el("opakovat").onclick = () => {
        if (lastFailedAction && typeof lastFailedAction.action === "function") {
            perform(lastFailedAction.action, lastFailedAction.options);
            return;
        }
        perform(load, { pendingText: "Načítám katalog kurzů…" });
    };
    perform(load, { pendingText: "Načítám katalog kurzů…" });
}
