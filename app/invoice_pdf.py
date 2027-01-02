"""Riconosce le fatture dal testo del PDF: DigiKey (UE, euro), Blue Robotics e Pure Pro Technology (dollari).

Se una cifra non torna si solleva ValueError: meglio registrare a mano che registrare sbagliato.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from purchase_import import CENT, LIMITS, ParsedLine

DIGIKEY_VAT = "DE239975861"
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), start=1)}
AMOUNT = r"\d[\d,]*\.\d+"


@dataclass
class ParsedInvoice:
    supplier: str
    number: str
    doc_date: date
    vat_regime: str
    lines: list[ParsedLine]
    extra_cost: Decimal
    total: Decimal
    currency: str = "EUR"
    kind: str = "FATTURA"
    vat_amount: Decimal | None = None
    note: str | None = None
    supplier_vat: str | None = None
    supplier_data: dict[str, str] | None = None  # indirizzo, cap, citta, nazione


def pdf_text(data: bytes) -> str:
    script = pathlib.Path(__file__).with_name("pdf_text.py")
    try:
        done = subprocess.run([sys.executable, "-I", str(script)], input=data, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise ValueError("PDF troppo lungo da leggere.")
    if done.returncode:
        raise ValueError("PDF illeggibile.")
    return done.stdout.decode("utf-8")


def parse_invoice(text: str) -> ParsedInvoice | None:
    """None se il fornitore non e tra quelli riconosciuti."""
    if DIGIKEY_VAT in text:
        return _digikey(text)
    if "sales@bluerobotics.com" in text and "Account Name: Blue Robotics" in text:
        return _blue_robotics(text)
    if re.search(r"Beneficiary: *Pure Pro Technology", text):
        return _pure_pro(text)
    import invoice_formats  # usa ParsedInvoice di questo modulo
    return invoice_formats.read(text)


def _number(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ""))  # formato inglese: 1,234.56


def _doc_date(supplier: str, month: str, day: str, year: str) -> date:
    try:
        return date(int(year), MONTHS[month[:3]], int(day))
    except (KeyError, ValueError):
        raise ValueError(f"{supplier}: data della fattura non valida.")


def _checked(supplier: str, n: int, qty: str, unit: str, amount: str) -> tuple[Decimal, Decimal]:
    q, a = Decimal(qty), _number(amount)
    if not q or abs(q * _number(unit) - a) > CENT:
        raise ValueError(f"{supplier}: l'importo della riga {n} non torna.")
    return q, a


def _blue_robotics(text: str) -> ParsedInvoice:
    name = "Blue Robotics"
    number = re.search(r"Order Number: *(\d+)", text)
    day = re.search(r"Order Date: *([A-Z][a-z]+) (\d{1,2}), (\d{4})", text)
    if not number or not day or "All prices are US Dollars" not in text:
        raise ValueError(f"{name}: numero, data o valuta non trovati.")
    sums = {k: re.search(rf"^{k} +\$({AMOUNT}) *$", text, re.M) for k in ("Subtotal", "Taxes", "Shipping", "Total")}
    if not all(sums.values()):
        raise ValueError(f"{name}: totali non trovati.")
    subtotal, taxes, shipping, total = (_number(m[1]) for m in sums.values())
    header = r"^Product HS Code .*Total *$"
    table = re.split(header, text[:sums["Subtotal"].start()], maxsplit=1, flags=re.M)
    if len(table) != 2:
        raise ValueError(f"{name}: tabella non trovata.")
    body = re.sub(header + r"\n?", "", table[1], flags=re.M)  # intestazione ripetuta a ogni pagina

    lines: list[ParsedLine] = []
    pos = 0
    for n, m in enumerate(re.finditer(rf"^(.*?) ?(\d+) \$({AMOUNT}) \$({AMOUNT}) *$", body, re.M), start=1):
        product = body[pos:m.start()]
        pos = m.end()
        sku = re.search(r"^SKU: *(\S+)", product, re.M)
        title = " ".join(re.split(r"^(?:Revision|SKU):", product, maxsplit=1, flags=re.M)[0].split())
        if not sku or not title:
            raise ValueError(f"{name}: articolo della riga {n} non leggibile.")
        qty, amount = _checked(name, n, m[2], m[3], m[4])
        lines.append(ParsedLine(description=title[:LIMITS["description"]], qty=qty, amount=amount,
                                supplier_code=sku[1][:LIMITS["supplier_code"]], mpn=sku[1][:LIMITS["mpn"]], manufacturer=name))
    if body[pos:].strip() or taxes or sum((l.amount for l in lines), Decimal(0)) != subtotal or subtotal + shipping != total:
        raise ValueError(f"{name}: righe, tasse, sconti o totale non tornano.")
    return ParsedInvoice(name, number[1], _doc_date(name, day[1], day[2], day[3]), "EXTRA_UE_BENI", lines, shipping, total, "USD")


def _pure_pro(text: str) -> ParsedInvoice:
    """Foglio Excel scritto a mano dal fornitore: si accetta solo se ogni conto torna."""
    name = "Pure Pro Technology"
    number = re.search(r"^No\.: *(\S+)", text, re.M)
    day = re.search(r"Date: *([A-Z][a-z]+)\.? *(\d{1,2})(?:st|nd|rd|th)?, *(\d{4})", text)
    total = re.search(rf"^Total +(\d+) +US\$({AMOUNT}) *$", text, re.M)
    head = re.search(r"TOTAL AMOUNT *\( *USD *\)", text)
    if not number or not day or not total or not head or head.end() > total.start():
        raise ValueError(f"{name}: numero, data o totale non trovati.")
    body = text[head.end():total.start()]
    ship = re.search(rf"^Shipping Cost.*US\$({AMOUNT}) *$", body, re.M)
    shipping = _number(ship[1]) if ship else Decimal(0)
    rows = body[:ship.start()] if ship else body

    lines: list[ParsedLine] = []
    pos = 0
    for n, m in enumerate(re.finditer(rf"^\s*(\d+)\s+(.+?)\s+(\d+)\s+US\$({AMOUNT})\s+US\$({AMOUNT}) *$", rows, re.M | re.S), start=1):
        if int(m[1]) != n or rows[pos:m.start()].strip():
            raise ValueError(f"{name}: manca la riga {n}.")
        pos = m.end()
        qty, amount = _checked(name, n, m[3], m[4], m[5])
        lines.append(ParsedLine(description=" ".join(m[2].split())[:LIMITS["description"]], qty=qty, amount=amount))
    goods = sum((l.amount for l in lines), Decimal(0))
    if not lines or rows[pos:].strip() or (ship and body[ship.end():].strip()) or sum(l.qty for l in lines) != Decimal(total[1]) \
            or goods + shipping != _number(total[2]):
        raise ValueError(f"{name}: la somma delle righe non coincide con il totale.")
    return ParsedInvoice(name, number[1], _doc_date(name, day[1], day[2], day[3]), "EXTRA_UE_BENI", lines, shipping, _number(total[2]), "USD")


def _digikey(text: str) -> ParsedInvoice:
    number = re.search(r"N\. fattura: *(\d+)", text)
    dates = re.search(r"(\d{2}-[A-Z][a-z]{2}-\d{4}) (\d{2})-([A-Z][a-z]{2})-(\d{4}) \d{2}-[A-Z][a-z]{2}-\d{4}\b", text)
    if not number or not dates or dates[3] not in MONTHS:
        raise ValueError("DigiKey: numero o data della fattura non trovati.")
    if "EUR €" not in text or not re.search(r"ART\. (138|141)\b", text):  # 141: triangolazione UE
        raise ValueError("DigiKey: non è una fattura UE in euro senza IVA.")

    starts = list(re.finditer(r"^(\d+) +(\d+) +(\d+) +(\d+) +PART: *(\S+)", text, re.M))
    lines: list[ParsedLine] = []
    for n, m in enumerate(starts, start=1):
        if int(m[1]) != n:
            raise ValueError(f"DigiKey: manca la riga {n}.")
        block = text[m.end():starts[n].start() if n < len(starts) else len(text)]
        price = re.search(rf"^DESC: *(.+?) +({AMOUNT}) +({AMOUNT}) *$", block, re.M)
        if not price:
            raise ValueError(f"DigiKey: prezzo della riga {n} non trovato.")
        qty, unit, amount = Decimal(m[4]), _number(price[2]), _number(price[3])
        if abs(qty * unit - amount) > CENT:
            raise ValueError(f"DigiKey: l'importo della riga {n} non torna.")
        if not qty:
            continue  # non spedita, quindi non fatturata

        def field(pattern, key):
            found = re.search(pattern, block, re.M)
            return found[1].strip()[:LIMITS[key]] or None if found else None
        lines.append(ParsedLine(
            description=price[1][:LIMITS["description"]], qty=qty, amount=amount.quantize(CENT),
            supplier_code=m[5][:LIMITS["supplier_code"]], mpn=field(r"^NS-PID: *(.+?) +S-PID:", "mpn"),
            manufacturer=field(r"^MFG *: *(.+?)(?: \(VA\))? *$", "manufacturer"), customer_ref=field(r"^CUST: *(.+)$", "customer_ref")))
    if not lines:
        raise ValueError("DigiKey: nessuna riga trovata.")

    # In fondo alla fattura gli importi da soli su una riga: totale netto ... totale addebitato.
    totals = [_number(t) for t in re.findall(rf"^({AMOUNT}) *$", text[starts[-1].end():], re.M)]
    goods = sum((l.amount for l in lines), Decimal(0))
    if not totals or totals[0] != goods or totals[-1] < goods:
        raise ValueError("DigiKey: la somma delle righe non coincide con il totale della fattura.")
    return ParsedInvoice("DigiKey", number[1], date(int(dates[4]), MONTHS[dates[3]], int(dates[2])), "UE_BENI",
                         lines, totals[-1] - goods, totals[-1])
