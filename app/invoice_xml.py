"""Fatture elettroniche italiane (FatturaPA) ricevute da DeepEx."""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal, InvalidOperation

from invoice_pdf import ParsedInvoice
from purchase_import import CENT, LIMITS, ParsedLine

KINDS = {"TD01": "FATTURA", "TD02": "FATTURA", "TD04": "NOTA_CREDITO", "TD05": "FATTURA", "TD06": "FATTURA", "TD24": "FATTURA", "TD25": "FATTURA"}
SELF_INVOICES = {"TD16", "TD17", "TD18", "TD19", "TD20", "TD21", "TD22", "TD23"}
# Il corriere anticipa l'IVA all'importazione: e un credito verso lo Stato, non un costo.
IMPORT_VAT = re.compile(r"(doganal|import).*\biva\b|\biva\b.*(doganal|import)", re.I)


class NotAnExpense(Exception):
    """Il file e leggibile ma non descrive una spesa (fattura emessa, ricevuta SdI, autofattura)."""


def _digits(vat: str) -> str:
    return re.sub(r"\D", "", vat)


def _tree(data: bytes) -> ET.Element:
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ValueError("Fattura elettronica: file XML non ammesso.")
    try:
        root = ET.fromstring(data.strip())
    except (ET.ParseError, LookupError, ValueError):
        raise ValueError("Fattura elettronica: file XML illeggibile.")
    for node in root.iter():  # i prefissi cambiano da un programma all'altro
        node.tag = node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""
    return root


def _text(node, path: str) -> str:
    return " ".join((node.findtext(path) or "").split())


def _num(node, path: str, default: str | None = None) -> Decimal:
    raw = _text(node, path) or default
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError):
        raise ValueError(f"Fattura elettronica: valore mancante o non valido ({path.rsplit('/', 1)[-1]}).")
    if not value.is_finite() or abs(value) >= 10**12:
        raise ValueError("Fattura elettronica: importo fuori intervallo.")
    return value


def _vat_id(party) -> str:
    return _digits(_text(party, "DatiAnagrafici/IdFiscaleIVA/IdCodice"))


def _address(seller) -> dict[str, str]:
    seat = seller.find("Sede")
    if seat is None:
        return {}
    street = f"{_text(seat, 'Indirizzo')} {_text(seat, 'NumeroCivico')}".strip()
    found = {"indirizzo": street[:250], "cap": _text(seat, "CAP")[:20], "citta": _text(seat, "Comune")[:120], "nazione": _text(seat, "Nazione")[:80]}
    return {k: v for k, v in found.items() if v}


def parse_fattura(data: bytes) -> ParsedInvoice | None:
    """None se l'XML non e una fattura elettronica."""
    root = _tree(data)
    if root.tag in ("FileMetadati", "RicevutaConsegna", "RicevutaScarto", "NotificaMancataConsegna", "AttestazioneTrasmissioneFattura"):
        raise NotAnExpense("File di servizio dello SdI, non una fattura.")
    if root.tag != "FatturaElettronica":
        return None
    own = _digits(os.environ.get("PN_COMPANY_VAT", ""))
    if not own:
        raise ValueError("Fattura elettronica: manca la partita IVA dell'azienda nella configurazione (PN_COMPANY_VAT).")
    seller, buyer = root.find("FatturaElettronicaHeader/CedentePrestatore"), root.find("FatturaElettronicaHeader/CessionarioCommittente")
    bodies = root.findall("FatturaElettronicaBody")
    if seller is None or buyer is None or len(bodies) != 1:
        raise ValueError("Fattura elettronica: struttura non prevista.")
    general = bodies[0].find("DatiGenerali/DatiGeneraliDocumento")
    if general is None:
        raise ValueError("Fattura elettronica: dati generali mancanti.")
    kind = _text(general, "TipoDocumento")
    if kind in SELF_INVOICES:
        raise NotAnExpense(f"Autofattura {kind}: la spesa è già nella fattura del fornitore estero.")
    if _vat_id(seller) == own:
        raise NotAnExpense("Fattura emessa da noi, non una spesa.")
    if own not in (_vat_id(buyer), _digits(_text(buyer, "DatiAnagrafici/CodiceFiscale"))):
        raise ValueError("Fattura elettronica: è intestata a un'altra partita IVA.")
    if kind not in KINDS:
        raise ValueError(f"Fattura elettronica: tipo {kind or 'mancante'} non previsto.")

    who = seller.find("DatiAnagrafici/Anagrafica")
    name = _text(who, "Denominazione") or f"{_text(who, 'Nome')} {_text(who, 'Cognome')}".strip() if who is not None else ""
    number = _text(general, "Numero")
    try:
        day = date.fromisoformat(_text(general, "Data")[:10])
    except ValueError:
        raise ValueError("Fattura elettronica: data non valida.")
    if not name or not number:
        raise ValueError("Fattura elettronica: fornitore o numero mancanti.")

    lines: list[ParsedLine] = []
    import_vat = Decimal(0)
    notes = []
    goods = bodies[0].find("DatiBeniServizi")
    for row in goods.findall("DettaglioLinee") if goods is not None else []:
        amount = _num(row, "PrezzoTotale").quantize(CENT)
        text = _text(row, "Descrizione")
        if awb := re.match(r"(\d{10}) ", text):
            notes.append(f"Spedizione {awb[1]}.")
        if not amount:
            continue  # riga solo descrittiva
        if IMPORT_VAT.search(text) and not _num(row, "AliquotaIVA", "0"):
            import_vat += amount
            continue
        qty = _num(row, "Quantita", "1").quantize(Decimal("0.0001"))
        lines.append(ParsedLine(description=(text or "Senza descrizione")[:LIMITS["description"]], qty=qty if 0 < qty < 10**9 else Decimal(1),
                                amount=amount, supplier_code=_text(row, "CodiceArticolo/CodiceValore")[:LIMITS["supplier_code"]] or None))
    if not lines:
        raise ValueError("Fattura elettronica: nessuna riga di costo.")
    summary = goods.findall("DatiRiepilogo")
    net = sum((_num(r, "ImponibileImporto") for r in summary), Decimal(0)).quantize(CENT) - import_vat
    vat = sum((_num(r, "Imposta") for r in summary), Decimal(0)).quantize(CENT) + import_vat
    fund = sum((_num(c, "ImportoContributoCassa") for c in general.findall("DatiCassaPrevidenziale")), Decimal(0)).quantize(CENT)
    gap = net - fund - sum((l.amount for l in lines), Decimal(0))
    if abs(gap) > max(Decimal("0.05"), CENT * len(lines)):
        raise ValueError("Fattura elettronica: la somma delle righe non coincide con l'imponibile.")
    if gap:
        lines.append(ParsedLine(description="Arrotondamento", qty=Decimal(1), amount=gap))
    if import_vat:
        notes.append(f"IVA all'importazione {import_vat} EUR, esclusa dal costo: per detrarla serve la bolletta doganale.")
    if fund:
        notes.append(f"Contributo cassa previdenziale {fund} EUR, ripartito sulle righe.")
    return ParsedInvoice(name[:200], number[:80], day, "ITALIA", lines, fund, net, _text(general, "Divisa") or "EUR",
                         kind=KINDS[kind], vat_amount=vat, note=" ".join(dict.fromkeys(notes)) or None, supplier_vat=_vat_id(seller) or None, supplier_data=_address(seller))
