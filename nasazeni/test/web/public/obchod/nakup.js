"use strict";

const el = (id) => document.getElementById(id);
const cartStorageName = "polarita-obchod-v2";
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
    const response = await fetch("/store/" + path, {
        method: httpMethod,
        credentials: "omit",
        cache: "no-store",
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
        let detail = "";
        try {
            const payload = await response.json();
            if (payload && payload.message) detail = " (" + payload.message + ")";
        } catch (_err) {
            detail = "";
        }
        throw new Error("Obchod vrátil HTTP " + response.status + detail + ".");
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
    if (emailInput && !emailInput.value && cart.email && !cart.email.endsWith("@polarita.test")) {
        emailInput.value = cart.email;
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
        return;
    }
    try {
        cart = await readCurrentCart();
    } catch (_err) {
        save({});
        cart = null;
        renderCart();
        return;
    }
    if (!cart) {
        save({});
        renderCart();
        return;
    }
    if (cart.completed_at) {
        await confirmCart();
        return;
    }
    await ensureShippingIfNeeded();
    renderCart();
}

async function addToCart(variantId, productTitle, feedbackEl) {
    el("potvrzeno").hidden = true;
    clearCheckoutMessages();
    const existingCartId = state().cart;
    if (!existingCartId) {
        const emailVal = (el("zakaznik-email") && el("zakaznik-email").value.trim()) || "objednavka@polarita.cz";
        const address = {
            first_name: "Zákazník",
            last_name: "Polarita",
            address_1: "Online objednávka",
            city: "Plzeň",
            postal_code: "30100",
            country_code: "cz",
        };
        const result = await store("carts", {
            region_id: config.region_id,
            email: emailVal,
            shipping_address: address,
            billing_address: address,
            items: [{ variant_id: variantId, quantity: 1 }],
        });
        save({ cart: result.cart.id });
    } else {
        await store("carts/" + existingCartId + "/line-items", {
            variant_id: variantId,
            quantity: 1,
        });
    }
    await syncCart();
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
    await store("carts/" + state().cart + "/line-items/" + lineItemId, { quantity: newQty });
    await syncCart();
}

async function removeItem(lineItemId) {
    if (!state().cart) return;
    await store("carts/" + state().cart + "/line-items/" + lineItemId, undefined, "DELETE");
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

    if (emailInput && (!email || !email.includes("@") || !email.includes("."))) {
        emailInput.focus();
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

    if (email) {
        await store("carts/" + state().cart, {
            email,
            billing_address: address,
            shipping_address: address,
        });
    }

    const fields = new URLSearchParams({
        fields: "id,completed_at,payment_collection.id,payment_collection.payment_sessions.provider_id",
    });
    cart = (await store("carts/" + state().cart + "?" + fields)).cart;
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

const emailField = el("zakaznik-email");
if (emailField) {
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
