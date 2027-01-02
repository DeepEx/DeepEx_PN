"""Pagina iniziale: che cosa c'e da fare, le spese dell'anno, lo stato del catalogo."""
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


def _todo(db: Session, docs: list, today: date) -> list[dict]:
    """Solo cio che aspetta l'utente, con il collegamento alla pagina dove si fa."""
    files = dict(db.query(PurchaseFile.status, func.count()).group_by(PurchaseFile.status).all())
    assign = sum(any(is_open(l) for l in d.lines) for d in docs)
    deadlines = [t for d in docs if d.sent_on is None and (t := td18_deadline(d))]
    late, soon = sum(t < today for t in deadlines), sum(today <= t <= today + timedelta(days=31) for t in deadlines)
    rows = [
        (files.get("DA_REGISTRARE", 0), "file da registrare a mano", "/purchases", ""),
        (files.get("DA_CONTROLLARE", 0), "fatture da confermare", "/purchases", ""),
        (assign, "spese senza categoria o progetto", "/purchases?todo=assign", ""),
        (late + soon, "TD18 da verificare con lo studio", "/purchases?todo=td18",
         ", ".join(t for t in (f"{late} oltre la scadenza" if late else "", f"{soon} entro un mese" if soon else "") if t)),
        (sum(d.sent_on is None for d in docs), "spese non segnate come consegnate allo studio", "/purchases?todo=send", ""),
        (len(parts_without_cost(db)), "articoli senza costo né distinta", "/admin/checks", "")]
    return [{"count": n, "text": t, "href": h, "detail": x} for n, t, h, x in rows if n]


@router.get("/", response_class=HTMLResponse)
def home(request: Request, year: str = "", user: str = Depends(page_user), db: Session = Depends(get_db)):
    today = date.today()
    docs = _documents(db, None).all()
    totals: dict[int, Decimal] = defaultdict(Decimal)
    for d in docs:
        totals[d.doc_date.year] += doc_eur(d)
    chosen = int(year) if year.isdecimal() and int(year) in totals else max(totals, default=today.year)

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
    highest = max(months)
    mail, folder = _mail_status(db), folder_reader.state if folder_reader.folder() else None
    return templates.TemplateResponse("index.html", {
        "request": request, "user": user, "todo": _todo(db, docs, today), "year": chosen, "total": totals.get(chosen, Decimal(0)),
        "years": sorted(totals.items(), reverse=True), "count": sum(d.doc_date.year == chosen for d in docs),
        "months": [{"name": n, "eur": v, "pct": float(max(v, Decimal(0)) / highest * 100) if highest > 0 else 0} for n, v in zip(MONTHS, months)],
        "groups": [("Per progetto", _bars(projects, TOP)), ("Per categoria", _bars(categories, TOP)), ("Per fornitore", _bars(suppliers, TOP))],
        "warnings": [w for w in (mail.get("error"), folder.error if folder else None) if w],
        "states": dict(db.query(PartNumber.stato, func.count()).group_by(PartNumber.stato).all()),
        "latest": db.query(PartNumber).order_by(PartNumber.created_at.desc(), PartNumber.pn.desc()).limit(6).all()})
