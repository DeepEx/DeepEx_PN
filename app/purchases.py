"""Fatture e spese: documenti, righe, progetti e riepiloghi.

Non e la contabilita ufficiale. Una fattura compila il costo standard di un P/N
solo se e vuoto; un costo gia scritto cambia solo con «Usa come costo».
"""
from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

import folder_reader
import mailbox_reader
from auth import get_user
from bom import document_types
from db import get_db
from models import BOMItem, MailState, PartNumber, PNHistory, PurchaseDocument, PurchaseFile, PurchaseLine, PurchaseTag, SalesInvoice, SalesLine, Supplier
from numbers_it import fmt_euro, parse_number, parse_positive
from purchase_import import ParsedLine, parse_order_table
from invoice_pdf import parse_invoice
from purchase_inbox import ISSUED, MAX_FILE, WAITING, find_rate, spread_tags, store_file, suggest_tags
from web import templates

router = APIRouter()
CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("1e12")
MAX_QTY = Decimal("1e9")

KINDS = {"FATTURA": "Fattura", "NOTA_CREDITO": "Nota di credito", "SCONTRINO": "Scontrino o ricevuta", "ALTRO": "Altro"}
REGIMES = {
    "ITALIA": "Italia, IVA in fattura",
    "UE_BENI": "Merce da fornitore UE, senza IVA",
    "EXTRA_UE_BENI": "Merce importata da fuori UE",
    "ESTERO_SERVIZI": "Servizio o software estero, senza IVA",
    "ALTRO": "Altro o da chiarire",
}
SEED = {
    "CATEGORIA": ("Componenti e materiali", "Lavorazioni e montaggio", "Attrezzatura", "Software",
                  "Commercialista e consulenze", "Trasferte", "Utenze", "Varie"),
    # "Generale" raccoglie i costi della societa che non sono di un progetto
    "PROGETTO": ("R&D", "Generale"),
}
UNASSIGNED = "Da assegnare"


class LoginRequired(Exception):
    pass


def page_user(request: Request) -> str:
    user = get_user(request)
    if not user:
        raise LoginRequired
    return user


async def login_redirect(request: Request, exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


async def form_data(request: Request):
    return await request.form()


def seed_tags(db: Session) -> None:
    """Voci iniziali, solo se la tabella e vuota: poi decide l'utente."""
    if db.query(PurchaseTag.id).first():
        return
    db.add_all([PurchaseTag(kind=k, name=n) for k, names in SEED.items() for n in names])
    db.commit()


# --- calcoli -----------------------------------------------------------------

def lines_total(doc: PurchaseDocument) -> Decimal:
    return sum((l.amount for l in doc.lines), Decimal(0))


def line_eur(doc: PurchaseDocument, line: PurchaseLine) -> Decimal:
    """Costo della riga in EUR con la sua quota di spedizione e dazi; negativo per le note di credito."""
    base = lines_total(doc)
    extra = doc.extra_cost * line.amount / base if base else Decimal(0)
    value = (line.amount + extra) * doc.rate_to_eur
    return -value if doc.kind == "NOTA_CREDITO" else value


def doc_eur(doc: PurchaseDocument) -> Decimal:
    value = (lines_total(doc) + doc.extra_cost) * doc.rate_to_eur
    return -value if doc.kind == "NOTA_CREDITO" else value


def is_open(line: PurchaseLine) -> bool:
    return line.category_id is None or line.project_id is None


def td18_deadline(doc: PurchaseDocument) -> date | None:
    """Merce UE: integrazione TD18 entro il 15 del mese successivo alla ricezione."""
    if doc.vat_regime != "UE_BENI" or doc.received_date is None:
        return None
    d = doc.received_date
    return date(d.year + d.month // 12, d.month % 12 + 1, 15)


def _ready(doc: PurchaseDocument, file: PurchaseFile) -> bool:
    """Si puo confermare senza aprirla: nessun avviso, righe assegnate, totale uguale al documento."""
    return (not file.message and bool(doc.lines) and all(l.category_id and l.project_id for l in doc.lines)
            and (doc.declared_net is None or lines_total(doc) + doc.extra_cost == doc.declared_net))


def spending_by_supplier(db: Session) -> dict[int, dict]:
    """Numero di spese e totale in EUR di ogni fornitore."""
    found: dict[int, dict] = {}
    for d in _documents(db, None).filter(PurchaseDocument.supplier_id.isnot(None)):
        row = found.setdefault(d.supplier_id, {"count": 0, "eur": Decimal(0)})
        row["count"] += 1
        row["eur"] += doc_eur(d)
    return found


def supplier_spending(db: Session, supplier_id: int) -> dict:
    """Le spese di un fornitore, con il totale per anno."""
    docs = db.query(PurchaseDocument).filter_by(supplier_id=supplier_id).order_by(PurchaseDocument.doc_date.desc(), PurchaseDocument.id.desc()).all()
    rows, years = [], {}
    for d in docs:
        eur = doc_eur(d)
        rows.append({"doc": d, "eur": eur})
        years[d.doc_date.year] = years.get(d.doc_date.year, Decimal(0)) + eur
    return {"rows": rows, "years": years}


def pn_purchases(db: Session, pn: str) -> list[dict]:
    rows = (db.query(PurchaseLine).join(PurchaseLine.document)
            .options(joinedload(PurchaseLine.document).selectinload(PurchaseDocument.lines))
            .filter(PurchaseLine.pn == pn)
            .order_by(PurchaseDocument.doc_date.desc(), PurchaseLine.id.desc()).all())
    result = []
    for l in rows:
        eur = line_eur(l.document, l)
        # per il materiale il prezzo al pezzo sarebbe quello del componente, non del P/N
        unit = eur / l.qty if l.pn_use == "ARTICOLO" and l.document.kind != "NOTA_CREDITO" else None
        result.append({"doc_id": l.document_id, "date": l.document.doc_date, "counterparty": l.document.counterparty,
                       "number": l.document.number, "description": l.description, "use": l.pn_use,
                       "qty": l.qty, "eur": eur, "unit_eur": unit, "line_id": l.id})
    return result


def can_take_cost(db: Session, part: PartNumber) -> bool:
    """Con una distinta il costo viene dai componenti; gli obsoleti e i documenti non si toccano."""
    return (part.stato != "OBSOLETO" and part.tipo_abbr not in document_types(db)
            and db.query(BOMItem).filter_by(parent_pn=part.pn).first() is None)


def set_cost(db: Session, part: PartNumber, unit: Decimal, doc: PurchaseDocument, user: str) -> bool:
    """Scrive il costo al pezzo in EUR, con la fattura da cui viene nello storico del P/N."""
    unit = unit.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if not 0 < unit < MAX_AMOUNT:
        return False
    old = None if part.costo_standard is None else f"{part.costo_standard} {part.valuta or 'EUR'}"
    part.costo_standard, part.valuta = unit, "EUR"
    db.add(PNHistory(pn=part.pn, user=user, action="COST_FROM_PURCHASE", details_json=json.dumps(
        {"modifiche": {"costo_standard": {"da": old, "a": f"{unit} EUR"}}, "spesa": doc.id, "documento": doc.number}, ensure_ascii=False)))
    return True


def fill_empty_costs(db: Session, doc: PurchaseDocument, user: str) -> list[str]:
    """Da il costo ai P/N comprati con questa fattura che non ne hanno. Piu righe dello stesso P/N fanno media."""
    if doc.kind == "NOTA_CREDITO":
        return []
    bought: dict[str, list[Decimal]] = {}
    for l in doc.lines:
        if l.pn and l.pn_use == "ARTICOLO":
            row = bought.setdefault(l.pn, [Decimal(0), Decimal(0)])
            row[0] += line_eur(doc, l)
            row[1] += l.qty
    filled = []
    for pn, (eur, qty) in bought.items():
        part = db.get(PartNumber, pn)
        if part.costo_standard is None and can_take_cost(db, part) and set_cost(db, part, eur / qty, doc, user):
            filled.append(f"{pn} {fmt_euro(part.costo_standard, 2 if part.costo_standard >= 1 else 4)} €")
    return filled


# --- lettura dei form --------------------------------------------------------

def _text(form, key: str, limit: int) -> str | None:
    value = str(form.get(key) or "").strip()
    if len(value) > limit:
        raise ValueError(f"Testo troppo lungo (massimo {limit} caratteri): {value[:40]}…")
    return value or None


def _date(form, key: str, label: str) -> date | None:
    raw = str(form.get(key) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{label}: data non valida.")


def _money(value: Decimal | None, label: str) -> Decimal | None:
    if value is None:
        return None
    if abs(value) >= MAX_AMOUNT:
        raise ValueError(f"{label}: valore fuori intervallo.")
    if value != value.quantize(CENT):
        raise ValueError(f"{label}: al massimo due decimali.")
    return value.quantize(CENT)


def _qty(raw, label="Quantità") -> Decimal:
    value = parse_positive(raw, label, allow_zero=False)
    if value is None:
        raise ValueError(f"{label}: campo obbligatorio.")
    return _check_qty(value, label)


def _check_qty(value: Decimal, label="Quantità") -> Decimal:
    if value >= MAX_QTY or value != value.quantize(Decimal("0.0001")):
        raise ValueError(f"{label}: valore fuori intervallo o con più di 4 decimali.")
    return value


def _read_header(db: Session, form, doc: PurchaseDocument) -> None:
    kind, regime = str(form.get("kind") or ""), str(form.get("vat_regime") or "")
    if kind not in KINDS or regime not in REGIMES:
        raise ValueError("Tipo di documento o regime IVA non valido.")
    name = _text(form, "counterparty", 200)
    if not name:
        raise ValueError("Fornitore: campo obbligatorio.")
    doc_date = _date(form, "doc_date", "Data del documento")
    if doc_date is None:
        raise ValueError("Data del documento: campo obbligatorio.")
    number = _text(form, "number", 80)
    if number is None and kind in ("FATTURA", "NOTA_CREDITO"):
        raise ValueError("Numero del documento: obbligatorio per fatture e note di credito.")

    currency = (_text(form, "currency", 3) or "EUR").upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Valuta: servono tre lettere, per esempio USD.")
    if currency == "EUR":
        rate = Decimal(1)
    else:
        rate = parse_positive(form.get("rate_to_eur"), "Cambio", allow_zero=False)
        if rate is None:
            found = find_rate(db, currency, doc_date)
            if found is None:
                raise ValueError(f"Cambio: non lo trovo. Scrivi quanti EUR vale 1 {currency}, oppure inseriscilo nella pagina Cambi.")
            rate = found[0]
        rate = rate.quantize(Decimal("0.00000001"))
        if not 0 < rate < 10**10:
            raise ValueError("Cambio: valore fuori intervallo.")

    supplier = db.query(Supplier).filter(func.lower(Supplier.name) == name.lower()).first()
    if number:
        same = (db.query(PurchaseDocument)
                .filter(func.lower(PurchaseDocument.counterparty) == name.lower(),
                        func.lower(PurchaseDocument.number) == number.lower(),
                        PurchaseDocument.doc_date.between(date(doc_date.year, 1, 1), date(doc_date.year, 12, 31))))
        if doc.id is not None:
            same = same.filter(PurchaseDocument.id != doc.id)
        if same.first():
            raise ValueError(f"Il documento {number} di {name} è già registrato per il {doc_date.year}.")

    values = dict(
        kind=kind, vat_regime=regime, counterparty=supplier.name if supplier else name,
        supplier_id=supplier.id if supplier else None, number=number, doc_date=doc_date,
        received_date=_date(form, "received_date", "Data di ricezione"),
        paid_on=_date(form, "paid_on", "Data di pagamento"), sent_on=_date(form, "sent_on", "Data di consegna allo studio"),
        currency=currency, rate_to_eur=rate,
        extra_cost=_money(parse_positive(form.get("extra_cost"), "Spedizione e dazi"), "Spedizione e dazi") or Decimal(0),
        declared_net=_money(parse_positive(form.get("declared_net"), "Imponibile"), "Imponibile"),
        vat_amount=_money(parse_positive(form.get("vat_amount"), "IVA"), "IVA"),
        file_ref=_text(form, "file_ref", 500), note=_text(form, "note", 5000),
    )
    for key, value in values.items():
        setattr(doc, key, value)


def _tag_id(db: Session, raw, kind: str) -> int | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    tag = db.get(PurchaseTag, int(raw)) if raw.isdecimal() else None
    if tag is None or tag.kind != kind:
        raise ValueError("Categoria o progetto non valido.")
    return tag.id


def _tags(db: Session) -> dict:
    rows = db.query(PurchaseTag).order_by(PurchaseTag.name).all()
    return {"categories": [t for t in rows if t.kind == "CATEGORIA"],
            "projects": [t for t in rows if t.kind == "PROGETTO"]}


# --- pagine ------------------------------------------------------------------

def _period(year: str, db: Session) -> tuple[int | None, list[int]]:
    years = sorted({d.year for col in (PurchaseDocument.doc_date, SalesInvoice.doc_date) for (d,) in db.query(col).distinct()} | {date.today().year}, reverse=True)
    return (int(year) if year.isdecimal() and int(year) in years else None), years


def _documents(db: Session, year: int | None):
    q = db.query(PurchaseDocument).options(
        selectinload(PurchaseDocument.lines).joinedload(PurchaseLine.category),
        selectinload(PurchaseDocument.lines).joinedload(PurchaseLine.project))
    if year:
        q = q.filter(PurchaseDocument.doc_date.between(date(year, 1, 1), date(year, 12, 31)))
    return q.order_by(PurchaseDocument.doc_date.desc(), PurchaseDocument.id.desc())


def _filtered(db: Session, year: int | None, q: str, todo: str) -> list[PurchaseDocument]:
    docs = _documents(db, year)
    if q.strip():
        like = f"%{q.strip()}%"
        docs = docs.filter(or_(
            PurchaseDocument.counterparty.ilike(like), PurchaseDocument.number.ilike(like),
            PurchaseDocument.lines.any(or_(PurchaseLine.description.ilike(like), PurchaseLine.mpn.ilike(like), PurchaseLine.pn.ilike(like)))))
    docs = docs.all()
    if todo == "assign":
        docs = [d for d in docs if any(is_open(l) for l in d.lines)]
    elif todo == "td18":
        docs = [d for d in docs if d.sent_on is None and td18_deadline(d)]
    elif todo == "send":
        docs = [d for d in docs if d.sent_on is None]
    return docs


@router.get("/purchases", response_class=HTMLResponse)
def purchases_list(request: Request, year: str = "", q: str = "", todo: str = "", msg: str = "", err: str = "",
                   user: str = Depends(page_user), db: Session = Depends(get_db)):
    selected, years = _period(year, db)
    waiting = db.query(PurchaseFile).filter(PurchaseFile.status.in_(WAITING)).order_by(PurchaseFile.id).all()
    review = {f.document_id for f in waiting if f.document_id}
    found = {d.id: {"doc": d, "eur": doc_eur(d)} for d in db.query(PurchaseDocument).filter(PurchaseDocument.id.in_(review))} if review else {}
    ready = {f.id for f in waiting if f.status == "DA_CONTROLLARE" and f.document_id in found and _ready(found[f.document_id]["doc"], f)}
    rows = [{"doc": d, "eur": doc_eur(d), "open": sum(is_open(l) for l in d.lines),
             "deadline": td18_deadline(d) if d.sent_on is None else None, "review": d.id in review} for d in _filtered(db, selected, q, todo)]
    return templates.TemplateResponse("purchases.html", {
        "request": request, "user": user, "rows": rows, "years": years, "year": selected, "q": q, "todo": todo,
        "downloadable": {i for (i,) in db.query(PurchaseFile.id).filter(PurchaseFile.status.in_(WAITING), PurchaseFile.content.isnot(None))},
        "waiting": waiting, "found": found, "ready": ready, "mail": _mail_status(db), "folder": folder_reader.state if folder_reader.folder() else None, "message": msg or None, "error": err or None,
        "total": sum((r["eur"] for r in rows), Decimal(0)), "kinds": KINDS})


def _mail_status(db: Session) -> dict:
    """Quello che serve a video per accorgersi se la lettura della posta si e fermata."""
    cfg = mailbox_reader.settings()
    if cfg is None:
        return {"on": False}
    state = db.query(MailState).filter_by(account=cfg["user"]).first()
    last = state.last_ok if state else None
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return {"on": True, "error": state.last_error if state else None,
            "ago": None if last is None else int((datetime.now(timezone.utc) - last) / timedelta(minutes=1))}


def _waiting_file(db: Session, raw) -> PurchaseFile | None:
    raw = str(raw or "")
    row = db.get(PurchaseFile, int(raw)) if raw.isdecimal() else None
    return row if row is not None and row.status == "DA_REGISTRARE" else None


def _form_page(request, db, user, doc, values, error=None, status_code=200):
    return templates.TemplateResponse("purchase_form.html", {
        "request": request, "user": user, "doc": doc, "v": values, "error": error, "file": _waiting_file(db, values.get("file")), "kinds": KINDS, "regimes": REGIMES,
        "suppliers": db.query(Supplier.name).order_by(Supplier.name).all()}, status_code=status_code)


@router.get("/purchases/new", response_class=HTMLResponse)
def purchase_new(request: Request, file: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    values = {"kind": "FATTURA", "vat_regime": "ITALIA", "currency": "EUR"}
    if row := _waiting_file(db, file):
        values |= {"file": str(row.id), "received_date": row.received_date}
    return _form_page(request, db, user, None, values)


@router.post("/purchases/new")
def purchase_create(request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    try:
        doc = PurchaseDocument(created_by=user)
        _read_header(db, form, doc)
        parsed = parse_order_table(str(form.get("pasted") or ""))
        description = _text(form, "line_description", 500)
        if description and parsed:
            raise ValueError("Usa le righe incollate oppure la riga singola, non entrambe.")
        if description:
            if doc.declared_net is None:
                raise ValueError("Imponibile: obbligatorio quando scrivi una riga singola.")
            amount = doc.declared_net - doc.extra_cost
            if amount < 0:
                raise ValueError("Spedizione e dazi superano l'imponibile.")
            parsed = [ParsedLine(description=description, qty=Decimal(1), amount=amount)]
        if not parsed:
            raise ValueError("Servono le righe: incolla la tabella dell'ordine oppure descrivi la spesa.")
        for n, l in enumerate(parsed, start=1):
            _check_qty(l.qty, f"Riga {n}, quantità")
            doc.lines.append(PurchaseLine(line_no=n, **{**vars(l), "amount": _money(l.amount, f"Riga {n}, importo")}))
    except ValueError as e:
        db.rollback()
        return _form_page(request, db, user, None, form, str(e), 400)
    db.add(doc)
    db.flush()
    suggest_tags(db, doc)
    if row := _waiting_file(db, form.get("file")):
        row.document_id, row.status, row.message = doc.id, "REGISTRATO", None
    db.commit()
    return RedirectResponse(f"/purchases/{doc.id}", status_code=303)


@router.post("/purchases/paste")
def invoice_paste(user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Registra una fattura dal testo copiato dalla pagina del fornitore (es. JLCPCB)."""
    text = "\n".join(l.rstrip() for l in str(form.get("text") or "").strip().splitlines())  # il browser manda \r\n
    try:
        if parse_invoice(text) is None:  # un testo che non si legge non resta tra i file in attesa
            raise ValueError("Non riconosco questa fattura: copia tutto il testo, dal numero al totale.")
        row = store_file(db, filename="fattura incollata.txt", content=text.encode(), source="MANUALE", received=date.today(), who=user)
    except ValueError as e:
        db.rollback()
        return RedirectResponse("/purchases?err=" + quote(str(e)), status_code=303)
    if row.document_id is None:
        return RedirectResponse("/purchases?err=" + quote(row.message or "Fattura non registrata."), status_code=303)
    return RedirectResponse(f"/purchases/{row.document_id}", status_code=303)


@router.post("/purchases/files")
def files_upload(user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Carica uno o piu file. Con «document» li allega a quel documento, altrimenti prova a riconoscerli."""
    raw = str(form.get("document") or "")
    doc = db.get(PurchaseDocument, int(raw)) if raw.isdecimal() else None
    back = f"/purchases/{doc.id}" if doc else "/purchases"
    done = []
    try:
        for upload in form.getlist("files"):
            if not getattr(upload, "filename", None):
                continue
            data = upload.file.read(MAX_FILE + 1)
            if len(data) > MAX_FILE or not data:
                raise ValueError(f"{upload.filename}: file vuoto o oltre 15 MB.")
            done.append(store_file(db, filename=upload.filename, content=data, source="MANUALE", received=date.today(), who=user, document=doc))
        if not done:
            raise ValueError("Scegli almeno un file.")
    except ValueError as e:
        db.rollback()
        return RedirectResponse(f"{back}?err=" + quote(str(e)), status_code=303)
    if len(done) == 1 and done[0].document_id:
        back = f"/purchases/{done[0].document_id}"
    if all((f.message or "").startswith(ISSUED) for f in done):
        back = "/sales"
    return RedirectResponse(f"{back}?msg=" + quote(f"File salvati: {len(done)}."), status_code=303)


@router.get("/purchases/files/{file_id}")
def file_download(file_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    row = db.get(PurchaseFile, file_id)
    if row is None or row.content is None:
        return RedirectResponse("/purchases", status_code=303)
    # sempre come download: il contenuto arriva da fuori e non deve essere eseguito nella pagina
    return Response(row.content, media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row.filename, safe=""), "X-Content-Type-Options": "nosniff"})


@router.post("/purchases/files/{file_id}/discard")
def file_discard(file_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    if row := _waiting_file(db, file_id):
        row.status = "SCARTATO"  # resta conservato, sparisce solo dall'elenco
        db.commit()
    return RedirectResponse("/purchases", status_code=303)


@router.post("/purchases/mail/check")
def mail_check(user: str = Depends(page_user)):
    mailbox_reader.wake.set()
    return RedirectResponse("/purchases?msg=" + quote("Controllo avviato: ricarica la pagina tra qualche secondo."), status_code=303)


@router.get("/purchases/report", response_class=HTMLResponse)
def purchases_report(request: Request, year: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    from sales import income_by_project, sales  # sales importa questo modulo
    selected, years = _period(year, db)
    cells: dict = defaultdict(Decimal)
    for doc in _documents(db, selected).all():
        for l in doc.lines:
            cells[(l.category.name if l.category else UNASSIGNED, l.project.name if l.project else UNASSIGNED)] += line_eur(doc, l)
        if doc.extra_cost and not lines_total(doc):  # niente su cui ripartire: resta visibile
            cells[(UNASSIGNED, UNASSIGNED)] += doc_eur(doc)

    def names(pos):
        return sorted({k[pos] for k in cells}, key=lambda n: (n == UNASSIGNED, n.lower()))
    cats, dests = names(0), names(1)
    table = [{"name": c, "cells": [cells.get((c, d)) for d in dests],
              "total": sum((v for k, v in cells.items() if k[0] == c), Decimal(0))} for c in cats]
    spent = {d: sum((v for k, v in cells.items() if k[1] == d), Decimal(0)) for d in dests}
    income = income_by_project(sales(db, selected))
    margins = [{"name": p, "income": income.get(p, Decimal(0)), "spent": spent.get(p, Decimal(0))}
               for p in sorted({*spent, *income}, key=lambda n: (n == UNASSIGNED, n.lower()))]
    return templates.TemplateResponse("purchases_report.html", {
        "margins": margins, "income_total": sum(income.values(), Decimal(0)),
        "request": request, "user": user, "years": years, "year": selected, "projects": dests, "table": table,
        "column_totals": list(spent.values()),
        "total": sum(cells.values(), Decimal(0))})


def _csv_text(value) -> str:
    """Un testo che comincia come una formula non deve essere eseguito da Excel."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _csv_num(value, places="0.01") -> str:
    if value is None:
        return ""
    return str(value.quantize(Decimal(places), rounding=ROUND_HALF_UP)).replace(".", ",")


@router.get("/purchases/export.csv")
def purchases_export(year: str = "", q: str = "", todo: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    """Una riga per ogni riga di documento, per Excel italiano. Stessi filtri dell'elenco."""
    selected, _ = _period(year, db)
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Data", "Ricevuta", "Tipo", "Fornitore", "Numero", "Regime IVA", "Valuta", "Cambio", "Pagata il", "Allo studio il", "File",
                "Riga", "Codice fornitore", "Codice produttore", "Descrizione", "Quantità", "Importo riga", "Costo EUR con spese",
                "Categoria", "Progetto", "P/N", "Uso P/N"])
    for d in _filtered(db, selected, q, todo):
        head = [d.doc_date, d.received_date or "", KINDS[d.kind], _csv_text(d.counterparty), _csv_text(d.number), REGIMES[d.vat_regime],
                d.currency, _csv_num(d.rate_to_eur, "0.00000001"), d.paid_on or "", d.sent_on or "", _csv_text(d.file_ref)]
        for l in d.lines:
            w.writerow(head + [l.line_no, _csv_text(l.supplier_code), _csv_text(l.mpn), _csv_text(l.description), _csv_num(l.qty, "0.0001"),
                               _csv_num(-l.amount if d.kind == "NOTA_CREDITO" else l.amount), _csv_num(line_eur(d, l), "0.0001"),
                               _csv_text(l.category.name if l.category else None), _csv_text(l.project.name if l.project else None),
                               _csv_text(l.pn), l.pn_use or ""])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="spese-{selected or "tutte"}.csv"'})


@router.get("/purchases/tags", response_class=HTMLResponse)
def tags_page(request: Request, err: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    return templates.TemplateResponse("purchase_tags.html", {"request": request, "user": user, "error": err or None, **_tags(db)})


@router.post("/purchases/tags")
def tag_add(user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    kind, name = str(form.get("kind") or ""), str(form.get("name") or "").strip()
    err = ""
    if kind not in SEED or not name or len(name) > 80:
        err = "Nome mancante o troppo lungo."
    elif db.query(PurchaseTag).filter(PurchaseTag.kind == kind, func.lower(PurchaseTag.name) == name.lower()).first():
        err = f"{name} esiste già."
    else:
        db.add(PurchaseTag(kind=kind, name=name))
        db.commit()
    return RedirectResponse("/purchases/tags" + (f"?err={quote(err)}" if err else ""), status_code=303)


@router.post("/purchases/tags/{tag_id}/delete")
def tag_delete(tag_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    tag = db.get(PurchaseTag, tag_id)
    if tag:
        used = db.query(func.count(PurchaseLine.id)).filter(
            or_(PurchaseLine.category_id == tag_id, PurchaseLine.project_id == tag_id)).scalar()
        used += db.query(func.count(SalesLine.id)).filter_by(project_id=tag_id).scalar()
        if used:
            return RedirectResponse("/purchases/tags?err=" + quote(f"{tag.name} è usata da {used} righe: non si può eliminare."), status_code=303)
        db.delete(tag)
        db.commit()
    return RedirectResponse("/purchases/tags", status_code=303)


def _detail_page(request, db, user, doc, error=None, message=None, form=None, status_code=200):
    net = lines_total(doc) + doc.extra_cost
    files = db.query(PurchaseFile).filter_by(document_id=doc.id).order_by(PurchaseFile.id).all()
    return templates.TemplateResponse("purchase_detail.html", {
        "request": request, "user": user, "doc": doc, "error": error, "message": message, "form": form,
        "files": files, "review": next((f for f in files if f.status == "DA_CONTROLLARE"), None),
        "rows": [{"line": l, "eur": line_eur(doc, l)} for l in doc.lines], "net": net, "eur": doc_eur(doc),
        "mismatch": doc.declared_net is not None and doc.declared_net != net, "deadline": td18_deadline(doc),
        "open": sum(is_open(l) for l in doc.lines), "kinds": KINDS, "regimes": REGIMES,
        "pns": db.query(PartNumber.pn, PartNumber.descrizione).filter(PartNumber.tipo_abbr.notin_(document_types(db))).order_by(PartNumber.pn).all(),
        **_tags(db)}, status_code=status_code)


@router.get("/purchases/{doc_id}", response_class=HTMLResponse)
def purchase_detail(doc_id: int, request: Request, msg: str = "", err: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    doc = db.get(PurchaseDocument, doc_id)
    if not doc:
        return RedirectResponse("/purchases", status_code=303)
    return _detail_page(request, db, user, doc, message=msg or None, error=err or None)


@router.post("/purchases/confirm-assigned")
def purchase_confirm_assigned(user: str = Depends(page_user), db: Session = Depends(get_db)):
    """Conferma i documenti in attesa che hanno tutte le righe assegnate e i conti che tornano."""
    done = 0
    for row in db.query(PurchaseFile).filter_by(status="DA_CONTROLLARE").filter(PurchaseFile.document_id.isnot(None)).all():
        if _ready(db.get(PurchaseDocument, row.document_id), row):
            row.status, done = "REGISTRATO", done + 1
    db.commit()
    return RedirectResponse("/purchases?msg=" + quote(f"Spese confermate: {done}."), status_code=303)


@router.post("/purchases/{doc_id}/confirm")
def purchase_confirm(doc_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    """Conferma un documento registrato in automatico."""
    db.query(PurchaseFile).filter_by(document_id=doc_id, status="DA_CONTROLLARE").update({"status": "REGISTRATO"})
    db.commit()
    return RedirectResponse("/purchases", status_code=303)


@router.post("/purchases/{doc_id}/assign")
def purchase_assign(doc_id: int, request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Salva categoria, progetto e P/N di tutte le righe; se una e sbagliata non salva niente."""
    doc = db.get(PurchaseDocument, doc_id)
    if not doc:
        return RedirectResponse("/purchases", status_code=303)
    try:
        bulk_cat = _tag_id(db, form.get("bulk_category"), "CATEGORIA")
        bulk_dest = _tag_id(db, form.get("bulk_project"), "PROGETTO")
        doc_types = document_types(db)
        for l in list(doc.lines):
            if f"category_{l.id}" not in form:
                continue  # riga aggiunta da un'altra scheda dopo l'apertura della pagina
            picked = f"pick_{l.id}" in form
            category = bulk_cat if picked and bulk_cat else _tag_id(db, form.get(f"category_{l.id}"), "CATEGORIA")
            project = bulk_dest if picked and bulk_dest else _tag_id(db, form.get(f"project_{l.id}"), "PROGETTO")
            pn = str(form.get(f"pn_{l.id}") or "").strip() or None
            if pn:
                part = db.get(PartNumber, pn)
                if part is None:
                    raise ValueError(f"Riga {l.line_no}: il P/N {pn} non esiste.")
                if part.tipo_abbr in doc_types:
                    raise ValueError(f"Riga {l.line_no}: {pn} è un documento, non ha un costo.")
            use = "MATERIALE" if form.get(f"use_{l.id}") == "MATERIALE" else "ARTICOLO"
            split_raw = str(form.get(f"split_{l.id}") or "").strip()
            if split_raw:
                moved = _qty(split_raw, f"Riga {l.line_no}, pezzi da separare")
                if moved >= l.qty:
                    raise ValueError(f"Riga {l.line_no}: i pezzi da separare devono essere meno di quelli della riga.")
                part_amount = (l.amount * moved / l.qty).quantize(CENT, rounding=ROUND_HALF_UP)
                doc.lines.append(PurchaseLine(
                    line_no=l.line_no, supplier_code=l.supplier_code, mpn=l.mpn, manufacturer=l.manufacturer,
                    description=l.description, customer_ref=l.customer_ref, qty=moved, amount=part_amount, category_id=category))
                l.qty -= moved
                l.amount -= part_amount
            l.category_id, l.project_id, l.pn, l.pn_use = category, project, pn, use if pn else None
    except ValueError as e:
        db.rollback()
        return _detail_page(request, db, user, db.get(PurchaseDocument, doc_id), error=str(e), form=form, status_code=400)
    db.flush()
    costed = fill_empty_costs(db, doc, user)
    filled = spread_tags(db, doc)
    done = "Righe salvate."
    if costed:
        done += f" Costo al pezzo compilato: {'; '.join(costed[:5])}{' e altri' if len(costed) > 5 else ''}."
    if filled:
        done += f" Compilate anche {filled} fatture dello stesso fornitore, da confermare." if filled > 1 else " Compilata anche un'altra fattura dello stesso fornitore, da confermare."
    if "confirm" in form:
        db.query(PurchaseFile).filter_by(document_id=doc_id, status="DA_CONTROLLARE").update({"status": "REGISTRATO"})
    db.commit()
    return RedirectResponse(("/purchases" if "confirm" in form else f"/purchases/{doc_id}") + "?msg=" + quote(done), status_code=303)


@router.post("/purchases/lines/{line_id}/use-cost")
def purchase_use_cost(line_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    """«Usa come costo» nella scheda del P/N: sostituisce il costo con quello di questo acquisto."""
    l = db.get(PurchaseLine, line_id)
    if not l or not l.pn:
        return RedirectResponse("/purchases", status_code=303)
    pn = l.pn
    part = db.get(PartNumber, pn)
    if l.pn_use == "ARTICOLO" and l.document.kind != "NOTA_CREDITO" and can_take_cost(db, part):
        set_cost(db, part, line_eur(l.document, l) / l.qty, l.document, user)
        db.commit()
    return RedirectResponse("/pn/" + quote(pn, safe=""), status_code=303)


@router.post("/purchases/{doc_id}/lines")
def purchase_line_add(doc_id: int, request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    doc = db.get(PurchaseDocument, doc_id)
    if not doc:
        return RedirectResponse("/purchases", status_code=303)
    try:
        description = _text(form, "description", 500)
        amount = _money(parse_number(form.get("amount"), "Importo"), "Importo")  # negativo ammesso: sconti
        if not description or amount is None:
            raise ValueError("Nuova riga: servono descrizione e importo.")
        qty = _qty(form.get("qty"))
    except ValueError as e:
        db.rollback()
        return _detail_page(request, db, user, doc, error=str(e), status_code=400)
    doc.lines.append(PurchaseLine(line_no=max((l.line_no for l in doc.lines), default=0) + 1,
                                  description=description, qty=qty, amount=amount))
    db.commit()
    return RedirectResponse(f"/purchases/{doc_id}", status_code=303)


@router.post("/purchases/{doc_id}/lines/{line_id}/delete")
def purchase_line_delete(doc_id: int, line_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    line = db.get(PurchaseLine, line_id)
    if line and line.document_id == doc_id:
        db.delete(line)
        db.commit()
    return RedirectResponse(f"/purchases/{doc_id}", status_code=303)


HEADER_FIELDS = ("kind", "vat_regime", "counterparty", "number", "currency", "file_ref", "note",
                 "doc_date", "received_date", "paid_on", "sent_on")


@router.get("/purchases/{doc_id}/edit", response_class=HTMLResponse)
def purchase_edit_page(doc_id: int, request: Request, user: str = Depends(page_user), db: Session = Depends(get_db)):
    doc = db.get(PurchaseDocument, doc_id)
    if not doc:
        return RedirectResponse("/purchases", status_code=303)
    values = {k: getattr(doc, k) or "" for k in HEADER_FIELDS}
    to_input = templates.env.filters["dec_input"]
    values |= {k: to_input(getattr(doc, k), 2) for k in ("extra_cost", "declared_net", "vat_amount")}
    values["rate_to_eur"] = "" if doc.currency == "EUR" else to_input(doc.rate_to_eur, 8)
    return _form_page(request, db, user, doc, values)


@router.post("/purchases/{doc_id}/edit")
def purchase_edit(doc_id: int, request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    doc = db.get(PurchaseDocument, doc_id)
    if not doc:
        return RedirectResponse("/purchases", status_code=303)
    try:
        _read_header(db, form, doc)
    except ValueError as e:
        db.rollback()
        return _form_page(request, db, user, db.get(PurchaseDocument, doc_id), form, str(e), 400)
    db.commit()
    return RedirectResponse(f"/purchases/{doc_id}", status_code=303)


@router.post("/purchases/{doc_id}/delete")
def purchase_delete(doc_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    doc = db.get(PurchaseDocument, doc_id)
    if doc:
        # il file resta e torna tra quelli da registrare
        db.query(PurchaseFile).filter_by(document_id=doc_id).update({"document_id": None, "status": "DA_REGISTRARE", "message": "Il documento registrato è stato eliminato."})
        db.delete(doc)
        db.commit()
    return RedirectResponse("/purchases", status_code=303)
