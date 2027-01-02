"""Riconosce le fatture dal testo del PDF. Per ora solo DigiKey, fatture UE in euro.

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
    return _digikey(text) if DIGIKEY_VAT in text else None


def _number(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ""))  # formato inglese: 1,234.56


def _digikey(text: str) -> ParsedInvoice:
    number = re.search(r"N\. fattura: *(\d+)", text)
    dates = re.search(r"(\d{2}-[A-Z][a-z]{2}-\d{4}) (\d{2})-([A-Z][a-z]{2})-(\d{4}) \d{2}-[A-Z][a-z]{2}-\d{4}\b", text)
    if not number or not dates or dates[3] not in MONTHS:
        raise ValueError("DigiKey: numero o data della fattura non trovati.")
    if "EUR €" not in text or "ART. 138" not in text:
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
