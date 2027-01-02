"""Ricavi: fatture emesse, incassi e margine per progetto. Importi in EUR, IVA esclusa salvo dove indicato."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from db import get_db
from models import PurchaseFile, SalesInvoice, SalesLine
from numbers_it import parse_positive
from purchases import UNASSIGNED, _date, _money, _period, _tag_id, _tags, _text, form_data, page_user
from web import templates

router = APIRouter()
KINDS = {"FATTURA": "Fattura", "NOTA_CREDITO": "Nota di credito", "ALTRO": "Altro ricavo"}


def signed(inv: SalesInvoice, value: Decimal) -> Decimal:
    return -value if inv.kind == "NOTA_CREDITO" else value


def sale_net(inv: SalesInvoice) -> Decimal:
    return signed(inv, sum((l.amount for l in inv.lines), Decimal(0)))


def sale_open(inv: SalesInvoice) -> Decimal:
    """Quanto deve ancora arrivare; una nota di credito non saldata lo riduce."""
    return signed(inv, inv.payable - inv.collected)


def is_late(inv: SalesInvoice, today: date) -> bool:
    return sale_open(inv) > 0 and inv.due_date is not None and inv.due_date < today


def sales(db: Session, year: int | None = None):
    q = db.query(SalesInvoice).options(selectinload(SalesInvoice.lines).joinedload(SalesLine.project))
    if year:
        q = q.filter(SalesInvoice.doc_date.between(date(year, 1, 1), date(year, 12, 31)))
    return q.order_by(SalesInvoice.doc_date.desc(), SalesInvoice.id.desc())


def income_by_project(invoices) -> dict[str, Decimal]:
    found: dict[str, Decimal] = defaultdict(Decimal)
    for inv in invoices:
        for l in inv.lines:
            found[l.project.name if l.project else UNASSIGNED] += signed(inv, l.amount)
    return found


def _back(path: str, **params) -> RedirectResponse:
    query = "&".join(f"{k}={quote(v)}" for k, v in params.items())
    return RedirectResponse(path + (f"?{query}" if query else ""), status_code=303)


@router.get("/sales", response_class=HTMLResponse)
def sales_list(request: Request, year: str = "", q: str = "", todo: str = "", msg: str = "", err: str = "",
               user: str = Depends(page_user), db: Session = Depends(get_db)):
    selected, years = _period(year, db)
    query, today = sales(db, selected), date.today()
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(or_(SalesInvoice.customer.ilike(like), SalesInvoice.number.ilike(like), SalesInvoice.lines.any(SalesLine.description.ilike(like))))
    rows = [{"inv": i, "net": sale_net(i), "open": sale_open(i), "late": is_late(i, today), "projects": sorted({l.project.name for l in i.lines if l.project}),
             "assign": any(l.project_id is None for l in i.lines)} for i in query]
    if todo == "collect":
        rows = [r for r in rows if r["open"]]
    elif todo == "assign":
        rows = [r for r in rows if r["assign"]]
    return templates.TemplateResponse("sales.html", {
        "request": request, "user": user, "rows": rows, "years": years, "year": selected, "q": q, "todo": todo, "kinds": KINDS, "today": today,
        "total": sum((r["net"] for r in rows), Decimal(0)), "open": sum((r["open"] for r in rows), Decimal(0)), "message": msg or None, "error": err or None})


def _form_page(request, db, user, values, error=None, status_code=200):
    return templates.TemplateResponse("sale_form.html", {"request": request, "user": user, "v": values, "error": error, "kinds": KINDS, **_tags(db)}, status_code=status_code)


@router.get("/sales/new", response_class=HTMLResponse)
def sale_new(request: Request, user: str = Depends(page_user), db: Session = Depends(get_db)):
    return _form_page(request, db, user, {"kind": "ALTRO"})


@router.post("/sales/new")
def sale_create(request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Un ricavo scritto a mano, con una sola riga."""
    try:
        kind, customer, number = str(form.get("kind") or ""), _text(form, "customer", 200), _text(form, "number", 80)
        day, description = _date(form, "doc_date", "Data"), _text(form, "description", 500)
        net = _money(parse_positive(form.get("net"), "Imponibile", allow_zero=False), "Imponibile")
        vat = _money(parse_positive(form.get("vat_amount"), "IVA"), "IVA") or Decimal(0)
        if kind not in KINDS or not customer or not day or not description or net is None:
            raise ValueError("Servono tipo, cliente, data, descrizione e imponibile.")
        if kind != "ALTRO" and not number:
            raise ValueError("Il numero è obbligatorio per fatture e note di credito.")
        if number and sales(db, day.year).filter(SalesInvoice.kind == kind, func.lower(SalesInvoice.number) == number.lower()).first():
            raise ValueError(f"Il numero {number} è già registrato nel {day.year}.")
        inv = SalesInvoice(kind=kind, customer=customer, number=number, doc_date=day, vat_amount=vat, payable=net + vat, collected=Decimal(0),
                           due_date=_date(form, "due_date", "Scadenza"), note=_text(form, "note", 2000), created_by=user,
                           lines=[SalesLine(description=description, qty=Decimal(1), amount=net, project_id=_tag_id(db, form.get("project"), "PROGETTO"))])
    except ValueError as e:
        db.rollback()
        return _form_page(request, db, user, form, str(e), 400)
    db.add(inv)
    db.commit()
    return _back(f"/sales/{inv.id}", msg="Ricavo registrato.")


@router.post("/sales/collected")
def sales_collected(user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Segna come saldati per intero i documenti spuntati."""
    try:
        day = _date(form, "collected_on", "Data dell'incasso")
        ids = [int(i) for i in form.getlist("pick") if str(i).isdecimal()]
        if not day or not ids:
            raise ValueError("Spunta almeno un documento e scrivi la data dell'incasso.")
    except ValueError as e:
        return _back("/sales", err=str(e))
    done = 0
    for inv in db.query(SalesInvoice).filter(SalesInvoice.id.in_(ids)).all():
        if inv.collected != inv.payable:
            inv.collected, inv.collected_on, done = inv.payable, day, done + 1
    db.commit()
    return _back("/sales", msg=f"Segnati come incassati: {done}.")


def _detail_page(request, db, user, inv, error=None, message=None, form=None, status_code=200):
    return templates.TemplateResponse("sale_detail.html", {
        "request": request, "user": user, "inv": inv, "net": sale_net(inv), "open": sale_open(inv), "late": is_late(inv, date.today()), "kinds": KINDS,
        "file": db.get(PurchaseFile, inv.file_id) if inv.file_id else None, "form": form, "error": error, "message": message, **_tags(db)}, status_code=status_code)


@router.get("/sales/{sale_id}", response_class=HTMLResponse)
def sale_detail(sale_id: int, request: Request, msg: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    inv = db.get(SalesInvoice, sale_id)
    return _detail_page(request, db, user, inv, message=msg or None) if inv else _back("/sales")


@router.post("/sales/{sale_id}")
def sale_save(sale_id: int, request: Request, user: str = Depends(page_user), form=Depends(form_data), db: Session = Depends(get_db)):
    """Progetti delle righe, scadenza, incasso e note."""
    inv = db.get(SalesInvoice, sale_id)
    if inv is None:
        return _back("/sales")
    try:
        for l in inv.lines:
            l.project_id = _tag_id(db, form.get(f"project_{l.id}"), "PROGETTO")
        inv.due_date, inv.note = _date(form, "due_date", "Scadenza"), _text(form, "note", 2000)
        collected = _money(parse_positive(form.get("collected"), "Incassato"), "Incassato") or Decimal(0)
        day = _date(form, "collected_on", "Data dell'incasso")
        if collected > max(inv.payable, Decimal(0)):
            raise ValueError("L'incassato supera il totale da incassare.")
        if collected and not day:
            raise ValueError("Scrivi la data dell'incasso.")
        inv.collected, inv.collected_on = collected, day if collected else None
    except ValueError as e:
        db.rollback()
        return _detail_page(request, db, user, db.get(SalesInvoice, sale_id), error=str(e), form=form, status_code=400)
    db.commit()
    return _back(f"/sales/{sale_id}", msg="Salvato.")


@router.post("/sales/{sale_id}/delete")
def sale_delete(sale_id: int, user: str = Depends(page_user), db: Session = Depends(get_db)):
    if inv := db.get(SalesInvoice, sale_id):
        if inv.file_id:  # il file resta conservato ma non rientra da solo
            db.query(PurchaseFile).filter_by(id=inv.file_id).update({"status": "SCARTATO", "message": "Ricavo eliminato."})
        db.delete(inv)
        db.commit()
    return _back("/sales")
