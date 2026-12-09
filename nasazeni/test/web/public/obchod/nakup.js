"use strict";

const el = (id) => document.getElementById(id);
const cartStorageName = "polarita-obchod-v2";
const emailPlaceholder = "jmeno@firma.cz";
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

let config = null;
let catalog = [];
let cart = null;
let busy = false;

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
    const variants = Array.isArray(product.variants) ? product.variants : [];
    return variants.find((v) => v && v.calculated_price) || variants[0] || null;
}

function sortProducts(products) {
    return products.slice().sort((a, b) => {
        const va = primaryVariant(a);
        const vb = primaryVariant(b);
        const skuA = (va && va.sku) || (a.metadata && a.metadata.course_shortname) || "";
        const skuB = (vb && vb.sku) || (b.metadata && b.metadata.course_shortname) || "";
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

    const academyUrl = (config && config.academy_url) || "https://akademie.polarita.cz/";

    catalog.forEach((product) => {
        const variant = primaryVariant(product);
        if (!variant || !variant.calculated_price) return;

        const sku = variant.sku || (product.metadata && product.metadata.course_shortname) || "";
        const priceAmount = variant.calculated_price.calculated_amount;
        const priceCurrency = variant.calculated_price.currency_code || "czk";
        const hint = (product.metadata && product.metadata.enrol_key_hint) || "Online přístup do Akademie Polarita po uhrazení objednávky";

        const card = createNode("article", "kurz-karta");
        card.dataset.sku = sku;

        const metaRow = createNode("div", "kurz-meta");
        if (sku) metaRow.appendChild(createNode("span", "kurz-sku", sku));
        metaRow.appendChild(createNode("span", "kurz-typ", "Online kurz · Akademie Polarita"));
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

        const detailLink = createNode("a", "btn-sekundarni", "Detail v Akademii");
        detailLink.href = academyUrl;
        detailLink.target = "_blank";
        detailLink.rel = "noopener noreferrer";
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

function receipt(order) {
    el("kosik").hidden = true;
    const summary = "Číslo objednávky #" + order.display_id + " · Celkem " + money(order.total, order.currency_code) + " · Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě.";
    el("doklad").textContent = summary;
    el("potvrzeno").hidden = false;
}

async function confirmCart() {
    const result = await store("carts/" + state().cart + "/complete", {});
    if (result.type !== "order") {
        throw new Error(result.error && result.error.message ? result.error.message : "Obchod zatím nepotvrdil dokončení objednávky.");
    }
    const order = {
        display_id: result.order.display_id,
        total: result.order.total,
        currency_code: result.order.currency_code,
    };
    save({ order });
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

function renderCart() {
    const section = el("kosik");
    const itemsBox = el("kosik-polozky");
    if (!section || !itemsBox) return;

    if (!cart || !Array.isArray(cart.items) || cart.items.length === 0) {
        section.hidden = true;
        itemsBox.textContent = "";
        return;
    }

    itemsBox.textContent = "";
    cart.items.forEach((item) => {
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
    const existingCartId = state().cart;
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
        save({ cart: result.cart.id });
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
    if (kosik && !kosik.hidden) {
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

async function load() {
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

    if (state().order) {
        receipt(state().order);
        return;
    }
    await syncCart();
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
            fields: "id,completed_at,payment_collection.id,payment_collection.payment_sessions.provider_id",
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
    if (emailField) {
        if (!emailField.placeholder) {
            emailField.placeholder = emailPlaceholder;
        }
        if (emailField.value && isForbiddenDefaultEmail(emailField.value)) {
            emailField.value = "";
        }
        emailField.addEventListener("input", clearCheckoutMessages);
    }

    el("odeslat").onclick = () => perform(checkout, {
        pendingText: "Dokončuji objednávku…",
        doneText: "Objednávka byla úspěšně přijata.",
        triggerBtn: el("odeslat"),
        triggerBusyLabel: "Dokončuji objednávku…",
        statusEl: el("odeslat-stav"),
        errorEl: el("odeslat-chyba"),
    });
    el("novy").onclick = () => perform(async () => {
        save({});
        cart = null;
        clearCheckoutMessages();
        el("potvrzeno").hidden = true;
        await load();
    }, { pendingText: "Připravuji nový nákup…" });
    el("opakovat").onclick = () => perform(load, { pendingText: "Načítám katalog kurzů…" });
    perform(load, { pendingText: "Načítám katalog kurzů…" });
}
