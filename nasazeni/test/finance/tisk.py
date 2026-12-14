"""Tiskový stejnopis z ověřené tuzemské faktury ISDOC a evidence jedinečnosti VS."""
from datetime import date
from pathlib import Path
import re
import sqlite3
import sys
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
from isdoc import NS

TEST_IBAN = "CZ7900000000000000000000"  # Nulový účet a kód banky 0000 pouze pro TEST.
POLARITA_ACCOUNT = "6359094389/0800"
POLARITA_IBAN = "CZ5508000000006359094389"
POLARITA_BIC = "GIBACZPX"
POLARITA_RECIPIENT = "POLARITA S.R.O."
NSMAP = {"": NS}


class VsCollisionError(ValueError):
    """Vyvolá se při kolizi variabilního symbolu mezi dvěma různými objednávkami."""


def _imul32(a: int, b: int) -> int:
    return (a * b) & 0xFFFFFFFF


def hash_full_order_id_to_10_digit_vs(full_digits: str) -> str:
    """Deterministicky převede celé číselné ID (>10 číslic) na 10místný VS (1000000000–9999999999)."""
    text = str(full_digits or "")
    h1 = 0x811C9DC5
    h2 = 0x9E3779B9
    for idx, ch in enumerate(text):
        code = ord(ch)
        h1 ^= code
        h1 = _imul32(h1, 0x01000193)
        h2 ^= (code + ((idx + 1) * 31)) & 0xFF
        h2 = _imul32(h2, 0x85EBCA6B)
    h1 ^= h1 >> 16
    h1 = _imul32(h1, 0x7FEB352D)
    h2 ^= h2 >> 15
    h2 = _imul32(h2, 0x846CA68B)
    hi = 10000 + (h1 % 90000)
    lo = h2 % 100000
    return f"{hi}{lo:05d}"


def odvod_unikatni_vs(order_id: str | int) -> str:
    """Odvozuje VS z celého identifikátoru objednávky bez ztrátového ořezu posledních 10 číslic."""
    digits = re.sub(r"[^0-9]", "", str(order_id or ""))
    if not digits:
        raise ValueError("Identifikátor objednávky pro VS musí obsahovat číslice.")
    if len(digits) <= 10:
        if int(digits) <= 0:
            raise ValueError("Variabilní symbol musí být kladné číslo.")
        return digits
    return hash_full_order_id_to_10_digit_vs(digits)


class VsEvidenceLedger:
    """SQLite evidence jedinečnosti variabilních symbolů v platební evidenci."""

    def __init__(self, ledger_path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(ledger_path))
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vs_evidence (
                order_ref TEXT PRIMARY KEY,
                vs TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "VsEvidenceLedger":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def get(self, order_ref: str) -> str | None:
        row = self._conn.execute(
            "SELECT vs FROM vs_evidence WHERE order_ref = ?",
            (str(order_ref).strip(),),
        ).fetchone()
        return row[0] if row else None

    def owner_of(self, vs: str) -> str | None:
        row = self._conn.execute(
            "SELECT order_ref FROM vs_evidence WHERE vs = ?",
            (str(vs).strip(),),
        ).fetchone()
        return row[0] if row else None

    def verify_unique(self, order_ref: str, vs: str) -> str:
        ref = str(order_ref or "").strip()
        vs_clean = str(vs or "").strip()
        if not ref:
            raise ValueError("Chybí identifikátor objednávky (order_ref).")
        if not re.fullmatch(r"[0-9]{1,10}", vs_clean) or int(vs_clean) <= 0:
            raise ValueError(f"Neplatný variabilní symbol (vyžadováno 1–10 nenulových číslic): {vs!r}")
        existing_for_order = self.get(ref)
        if existing_for_order is not None:
            if existing_for_order != vs_clean:
                raise VsCollisionError(
                    f"Objednávka {ref!r} již má v evidenci přidělen jiný VS ({existing_for_order!r} != {vs_clean!r})."
                )
            return existing_for_order
        existing_owner = self.owner_of(vs_clean)
        if existing_owner is not None and existing_owner != ref:
            raise VsCollisionError(
                f"Kolize variabilního symbolu {vs_clean!r}: již přiřazen objednávce {existing_owner!r}, nelze použít pro {ref!r}."
            )
        self._conn.execute(
            "INSERT INTO vs_evidence (order_ref, vs) VALUES (?, ?)",
            (ref, vs_clean),
        )
        self._conn.commit()
        return vs_clean

    def allocate(self, order_ref: str, preferred_vs: str | int | None = None) -> str:
        """Idempotentně přidělí a uloží jedinečný 1–10místný VS pro objednávku."""
        ref = str(order_ref or "").strip()
        if not ref:
            raise ValueError("Chybí identifikátor objednávky (order_ref).")
        existing = self.get(ref)
        if existing is not None:
            return existing

        candidates: list[str] = []
        if preferred_vs is not None:
            pref_digits = re.sub(r"[^0-9]", "", str(preferred_vs))
            if pref_digits:
                if len(pref_digits) <= 10 and int(pref_digits) > 0:
                    candidates.append(pref_digits)
                else:
                    candidates.append(hash_full_order_id_to_10_digit_vs(pref_digits))
        else:
            ref_digits = re.sub(r"[^0-9]", "", ref)
            if ref_digits:
                candidates.append(odvod_unikatni_vs(ref_digits))
            else:
                candidates.append(hash_full_order_id_to_10_digit_vs(ref))

        for cand in candidates:
            owner = self.owner_of(cand)
            if owner is None or owner == ref:
                return self.verify_unique(ref, cand)

        for salt in range(1, 10000):
            cand = hash_full_order_id_to_10_digit_vs(f"{ref}#{salt}")
            owner = self.owner_of(cand)
            if owner is None:
                return self.verify_unique(ref, cand)
        raise VsCollisionError(f"Nepodařilo se alokovat jedinečný VS pro objednávku {ref!r}.")

    def sync_server_allocation(self, order_ref: str, server_vs: str) -> str:
        """Zaznamená a ověří autoritativní VS přidělený serverem (Medusa / PG public.polarita_vs_evidence)."""
        return self.verify_unique(order_ref, server_vs)

    def register_historical_orders(self, orders: list[dict] | tuple[dict, ...]) -> dict[str, list[str]]:
        """Zaregistruje jednoznačné historické VS objednávek a vrátí mapu zjištěných kolizí {vs: [order_ref, ...]}."""
        by_vs: dict[str, list[str]] = {}
        order_vs: list[tuple[str, str]] = []
        for raw_order in orders:
            if not isinstance(raw_order, dict):
                continue
            ref = str(raw_order.get("id") or raw_order.get("order_ref") or raw_order.get("display_id") or "").strip()
            if not ref:
                continue
            hist_vs = _extract_historical_vs_from_order(raw_order)
            if not hist_vs:
                disp = raw_order.get("display_id")
                if disp is not None:
                    clean_disp = str(disp).strip()
                    if re.fullmatch(r"[0-9]{1,10}", clean_disp) and int(clean_disp) > 0:
                        hist_vs = clean_disp
            if not hist_vs:
                continue
            by_vs.setdefault(hist_vs, [])
            if ref not in by_vs[hist_vs]:
                by_vs[hist_vs].append(ref)
            order_vs.append((ref, hist_vs))

        collisions: dict[str, list[str]] = {}
        for vs_val, refs in by_vs.items():
            existing_owner = self.owner_of(vs_val)
            all_refs = list(refs)
            if existing_owner and existing_owner not in all_refs:
                all_refs.insert(0, existing_owner)
            if len(all_refs) > 1:
                collisions[vs_val] = all_refs

        for ref, hist_vs in order_vs:
            if hist_vs in collisions:
                continue
            if self.get(ref) is None and self.owner_of(hist_vs) is None:
                self.verify_unique(ref, hist_vs)
        return collisions


def _extract_historical_vs_from_order(order_map: dict) -> str | None:
    """Vyhodnotí historické VS z obou metadatových tvarů (variable_symbol, vs, payment_vs) a hlídá rozpory."""
    meta = order_map.get("metadata") if isinstance(order_map.get("metadata"), dict) else {}
    raw_candidates = (
        order_map.get("variable_symbol"),
        order_map.get("vs"),
        order_map.get("payment_vs"),
        meta.get("variable_symbol"),
        meta.get("vs"),
        meta.get("payment_vs"),
    )
    valid_unique: list[str] = []
    for cand in raw_candidates:
        clean = str(cand or "").strip()
        if re.fullmatch(r"[0-9]{1,10}", clean) and int(clean) > 0:
            if clean not in valid_unique:
                valid_unique.append(clean)
    if len(valid_unique) > 1:
        ref = str(order_map.get("id") or order_map.get("display_id") or "").strip()
        raise VsCollisionError(
            f"Rozporné historické VS na objednávce {ref!r}: {valid_unique!r}."
        )
    return valid_unique[0] if valid_unique else None


def resolve_authoritative_vs(
    order: dict | None = None,
    *,
    order_ref: str | None = None,
    vs_ledger: VsEvidenceLedger | None = None,
) -> str:
    """Vyhodnotí autoritativní/historický VS z objednávky (server metadata) a volitelně jej ověří v evidenci VS."""
    order_map = order if isinstance(order, dict) else {}
    ref = str(order_ref or order_map.get("id") or order_map.get("display_id") or "").strip()
    historical_vs = _extract_historical_vs_from_order(order_map)
    if historical_vs:
        if vs_ledger is not None and ref:
            return vs_ledger.sync_server_allocation(ref, historical_vs)
        return historical_vs
    if not ref:
        raise ValueError("Chybí identifikátor objednávky pro odvození VS.")
    display_ref = order_map.get("display_id")
    if vs_ledger is not None:
        existing = vs_ledger.get(ref)
        if existing is not None:
            return existing
        return vs_ledger.allocate(ref, preferred_vs=display_ref)
    return odvod_unikatni_vs(display_ref if display_ref is not None else ref)


def spayd_pro_platbu(
    castka: str,
    vs: str,
    zprava: str = "",
    *,
    testovaci: bool = False,
    order_ref: str | None = None,
    vs_ledger: VsEvidenceLedger | None = None,
    order: dict | None = None,
) -> str:
    """Sestaví český platební řetězec SPAYD 1.0 (QR Platba) se zachováním historického VS a detekcí kolizí."""
    if not re.fullmatch(r"[0-9]{1,7}\.[0-9]{2}", str(castka)):
        raise ValueError("Částku nelze zapsat do QR platby.")
    if order is not None:
        vs_clean = resolve_authoritative_vs(order, order_ref=order_ref, vs_ledger=vs_ledger)
    elif vs_ledger is not None:
        candidate_vs = odvod_unikatni_vs(vs)
        ref = str(order_ref).strip() if order_ref is not None and str(order_ref).strip() else candidate_vs
        vs_clean = vs_ledger.verify_unique(ref, candidate_vs)
    else:
        vs_clean = odvod_unikatni_vs(vs)
    if testovaci:
        return f"SPD*1.0*ACC:{TEST_IBAN}*AM:{castka}*CC:CZK*X-VS:{vs_clean}*MSG:TEST NEHRADIT"
    msg_clean = re.sub(r"[*]+", " ", str(zprava or f"POLARITA {vs_clean}")).strip()[:60]
    return (
        f"SPD*1.0*ACC:{POLARITA_IBAN}+{POLARITA_BIC}"
        f"*AM:{castka}*CC:CZK*RN:{POLARITA_RECIPIENT}"
        f"*MSG:{msg_clean}*X-VS:{vs_clean}"
    )


def povinne(node, cesta):
    text = node.findtext(cesta, namespaces=NSMAP)
    if not text:
        raise ValueError("V podkladu tisku chybí " + cesta)
    return text


def model(xml, spis, *, vs_ledger: VsEvidenceLedger | None = None):
    root = ET.fromstring(xml)
    cislo = povinne(root, "ID")
    shoda = re.fullmatch(r"FAK-([0-9]{4})-([0-9]{5})", cislo)
    if (not shoda or povinne(root, "LocalCurrencyCode") != "CZK" or
            povinne(root, "Note") != f"TEST – vzor bez požadavku na úhradu. Spis {spis}."):
        raise ValueError("Podklad neodpovídá korunové faktuře daného spisu.")
    vs = "".join(shoda.groups())
    if vs_ledger is not None:
        vs_ledger.verify_unique(f"{spis}:{cislo}", vs)
    castka = povinne(root, "LegalMonetaryTotal/PayableAmount")
    if not re.fullmatch(r"[0-9]{1,7}\.[0-9]{2}", castka):
        raise ValueError("Částku nelze zapsat do testovací QR platby.")
    spayd = f"SPD*1.0*ACC:{TEST_IBAN}*AM:{castka}*CC:CZK*X-VS:{vs}*MSG:TEST NEHRADIT"
    radky = []
    for line in root.findall("InvoiceLines/InvoiceLine", NSMAP):
        qty = line.find("InvoicedQuantity", NSMAP)
        radky.append({"popis": povinne(line, "Item/Description"), "pocet": povinne(line, "InvoicedQuantity"),
                      "jednotka": {"HUR":"h", "C62":"ks"}[qty.attrib["unitCode"]],
                      "cena": povinne(line, "UnitPrice"), "zaklad": povinne(line, "LineExtensionAmount"),
                      "sazba": povinne(line, "ClassifiedTaxCategory/Percent")})
    return {"cislo": cislo, "spis": spis, "datum": date.fromisoformat(povinne(root, "IssueDate")).strftime("%d. %m. %Y"),
            "dodavatel": povinne(root, "AccountingSupplierParty/Party/PartyName/Name"),
            "odberatel": povinne(root, "AccountingCustomerParty/Party/PartyName/Name"),
            "zaklad": povinne(root, "LegalMonetaryTotal/TaxExclusiveAmount"),
            "dan": povinne(root, "TaxTotal/TaxAmount"), "celkem": castka, "vs": vs, "radky": radky}, spayd


def stejnopis(xml, spis, *, vs_ledger: VsEvidenceLedger | None = None):
    parent_dir = str(Path(__file__).resolve().parents[1])
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    from pdf_qr import precti, vytiskni

    data, payload = model(xml, spis, vs_ledger=vs_ledger)
    pdf = vytiskni(Path(__file__).with_name("faktura.typ"), data, payload)
    if precti(pdf) != payload:
        raise ValueError("QR přečtený z výtisku nesouhlasí s podkladem ISDOC.")
    return pdf
