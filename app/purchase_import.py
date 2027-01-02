"""Lettura delle righe copiate dalla pagina dell'ordine di un distributore.

Il formato provato e la tabella DigiKey in italiano. Le colonne si riconoscono dal nome:
una tabella senza intestazione riconoscibile e un errore, non un tentativo.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from decimal import Decimal

from numbers_it import parse_number

COLUMNS = {
    "supplier_code": ("codice componente digikey", "digikey part #", "digi-key part #", "digikey part number"),
    "mpn": ("codice produttore", "manufacturer part number"),
    "manufacturer": ("produttore", "manufacturer"),
    "description": ("descrizione", "description"),
    "customer_ref": ("riferimento cliente", "customer reference"),
    "qty": ("quantità", "quantita", "quantity"),
    "backorder": ("ordine arretrato", "backorder"),
    "unit_price": ("prezzo unitario", "unit price"),
    "amount": ("prezzo totale", "extended price"),
}
REQUIRED = ("description", "qty", "amount")
SUBTOTAL = ("totale parziale", "subtotal")
LIMITS = {"supplier_code": 120, "mpn": 120, "manufacturer": 160, "description": 500, "customer_ref": 300}
CENT = Decimal("0.01")


@dataclass
class ParsedLine:
    description: str
    qty: Decimal
    amount: Decimal
    supplier_code: str | None = None
    mpn: str | None = None
    manufacturer: str | None = None
    customer_ref: str | None = None


def parse_order_table(raw: str) -> list[ParsedLine]:
    """Restituisce le righe, o ValueError con il numero della riga che non torna."""
    text = raw.strip("\r\n")
    if not text.strip():
        return []
    first = text.splitlines()[0]
    delimiter = max("\t;,", key=first.count)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    header = [c.strip().lower() for c in rows[0]]
    index = {key: header.index(name) for key, names in COLUMNS.items() for name in names if name in header}
    missing = [key for key in REQUIRED if key not in index]
    if missing:
        raise ValueError("Righe incollate: manca l'intestazione della tabella. Copia anche la prima riga, "
                         "con Descrizione, Quantità e Prezzo totale.")

    def cell(row, key):
        pos = index.get(key)
        return row[pos].strip() if pos is not None and pos < len(row) else ""

    lines: list[ParsedLine] = []
    subtotal = None
    for n, row in enumerate(rows[1:], start=2):
        filled = [c.strip() for c in row if c.strip()]
        if not filled:
            continue
        where = f"Righe incollate, riga {n}"
        if any(c.lower().rstrip(":") in SUBTOTAL for c in filled):
            subtotal = parse_number(filled[-1], f"{where}, totale parziale")
            continue
        qty = parse_number(cell(row, "qty"), f"{where}, quantità")
        amount = parse_number(cell(row, "amount"), f"{where}, prezzo totale")
        description = cell(row, "description")
        if not description or qty is None or amount is None:
            raise ValueError(f"{where}: mancano descrizione, quantità o prezzo totale.")
        if qty <= 0 or amount < 0:
            raise ValueError(f"{where}: quantità o prezzo non validi.")
        unit = parse_number(cell(row, "unit_price"), f"{where}, prezzo unitario")
        if unit is not None and abs(qty * unit - amount) > CENT:
            raise ValueError(f"{where}: quantità per prezzo unitario non dà il prezzo totale.")
        backorder = parse_number(cell(row, "backorder"), f"{where}, ordine arretrato")
        if backorder:
            raise ValueError(f"{where}: ci sono pezzi in arretrato, quindi l'ordine non coincide con la fattura. "
                             "Togli dal testo i pezzi non fatturati.")
        text_fields = {k: cell(row, k)[:LIMITS[k]] or None for k in ("supplier_code", "mpn", "manufacturer", "customer_ref")}
        lines.append(ParsedLine(description=description[:LIMITS["description"]], qty=qty, amount=amount.quantize(CENT), **text_fields))
    if not lines:
        raise ValueError("Righe incollate: nessuna riga trovata sotto l'intestazione.")
    total = sum((l.amount for l in lines), Decimal(0))
    if subtotal is not None and subtotal != total:
        raise ValueError(f"Righe incollate: la somma è {total}, ma il totale parziale è {subtotal}. Manca qualche riga?")
    return lines
