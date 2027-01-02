"""Pagina iniziale: che cosa c'e da fare, ricavi e spese dell'anno, lo stato del catalogo."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

import folder_reader
from bom import parts_without_cost
from db import get_db
from models import PartNumber, PurchaseFile
from purchases import UNASSIGNED, _documents, _mail_status, doc_eur, is_open, line_eur, lines_total, page_user, td18_deadline
from sales import is_late, sale_net, sale_open, sales
from web import templates

router = APIRouter()
MONTHS = "gen feb mar apr mag giu lug ago set ott nov dic".split()
TOP = 6


def _bars(values: dict[str, Decimal], top: int | None = None) -> list[dict]:
    """Voci in ordine di importo, con la lunghezza della barra; oltre «top» finiscono in Altri."""
    rows = sorted(values.items(), key=lambda kv: (kv[0] == UNASSIGNED, -kv[1], kv[0]))
    if top and len(rows) > top + 1:
        rows = rows[:top] + [(f"Altri {len(rows) - top}", sum((v for _, v in rows[top:]), Decimal(0)))]
    longest = max((v for _, v in rows), default=Decimal(0))
    return [{"name": n, "eur": v, "pct": float(max(v, Decimal(0)) / longest * 100) if longest > 0 else 0} for n, v in rows]


def _todo(db: Session, docs: list, issued: list, today: date) -> list[dict]:
    """Solo cio che aspetta l'utente, con il collegamento alla pagina dove si fa."""
    files = dict(db.query(PurchaseFile.status, func.count()).group_by(PurchaseFile.status).all())
    assign = sum(any(is_open(l) for l in d.lines) for d in docs)
    deadlines = [t for d in docs if d.sent_on is None and (t := td18_deadline(d))]
    late, soon = sum(t < today for t in deadlines), sum(today <= t <= today + timedelta(days=31) for t in deadlines)
    overdue = sum(is_late(s, today) for s in issued)
    rows = [
        (files.get("DA_REGISTRARE", 0), "file da registrare a mano", "/purchases", ""),
        (files.get("DA_CONTROLLARE", 0), "fatture da confermare", "/purchases", ""),
        (assign, "spese senza categoria o progetto", "/purchases?todo=assign", ""),
        (late + soon, "TD18 da verificare con lo studio", "/purchases?todo=td18",
         ", ".join(t for t in (f"{late} oltre la scadenza" if late else "", f"{soon} entro un mese" if soon else "") if t)),
        (sum(d.sent_on is None for d in docs), "spese non segnate come consegnate allo studio", "/purchases?todo=send", ""),
        (sum(sale_open(s) > 0 for s in issued), "fatture emesse da incassare", "/sales?todo=collect", f"{overdue} oltre la scadenza" if overdue else ""),
        (sum(any(l.project_id is None for l in s.lines) for s in issued), "ricavi senza progetto", "/sales?todo=assign", ""),
        (len(parts_without_cost(db)), "articoli senza costo né distinta", "/admin/checks", "")]
    return [{"count": n, "text": t, "href": h, "detail": x} for n, t, h, x in rows if n]


@router.get("/", response_class=HTMLResponse)
def home(request: Request, year: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    today = date.today()
    docs, issued = _documents(db, None).all(), sales(db).all()
    totals: dict[int, Decimal] = defaultdict(Decimal)
    for d in docs:
        totals[d.doc_date.year] += doc_eur(d)
    incomes: dict[int, Decimal] = defaultdict(Decimal)
    for s in issued:
        incomes[s.doc_date.year] += sale_net(s)
    known = {*totals, *incomes}
    chosen = int(year) if year.isdecimal() and int(year) in known else max(known, default=today.year)

    months = [Decimal(0)] * 12
    projects, categories, suppliers = (defaultdict(Decimal) for _ in range(3))
    for d in (d for d in docs if d.doc_date.year == chosen):
        eur = doc_eur(d)
        months[d.doc_date.month - 1] += eur
        suppliers[d.counterparty] += eur
        for l in d.lines:
            projects[l.project.name if l.project else UNASSIGNED] += line_eur(d, l)
            categories[l.category.name if l.category else UNASSIGNED] += line_eur(d, l)
        if d.extra_cost and not lines_total(d):
            projects[UNASSIGNED] += eur
            categories[UNASSIGNED] += eur
    earned = [Decimal(0)] * 12
    for s in (s for s in issued if s.doc_date.year == chosen):
        earned[s.doc_date.month - 1] += sale_net(s)
    highest = max(months + earned)

    def height(v: Decimal) -> float:
        return float(max(v, Decimal(0)) / highest * 100) if highest > 0 else 0
    mail, folder = _mail_status(db), folder_reader.state if folder_reader.folder() else None
    return templates.TemplateResponse("index.html", {
        "request": request, "user": user, "todo": _todo(db, docs, issued, today), "year": chosen, "total": totals.get(chosen, Decimal(0)),
        "income": incomes.get(chosen, Decimal(0)), "to_collect": sum((sale_open(s) for s in issued), Decimal(0)),
        "years": sorted(known, reverse=True), "count": sum(d.doc_date.year == chosen for d in docs),
        "months": [{"name": n, "eur": v, "pct": height(v), "income": i, "income_pct": height(i)} for n, v, i in zip(MONTHS, months, earned)],
        "groups": [("Spese per progetto", _bars(projects, TOP)), ("Spese per categoria", _bars(categories, TOP)), ("Spese per fornitore", _bars(suppliers, TOP))],
        "warnings": [w for w in (mail.get("error"), folder.error if folder else None) if w],
        "states": dict(db.query(PartNumber.stato, func.count()).group_by(PartNumber.stato).all()),
        "latest": db.query(PartNumber).order_by(PartNumber.created_at.desc(), PartNumber.pn.desc()).limit(6).all()})
