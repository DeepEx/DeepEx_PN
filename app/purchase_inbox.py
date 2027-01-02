"""File in arrivo: conservazione, riconoscimento e registrazione automatica.

Un documento creato qui resta «da controllare» finche l'utente non lo conferma.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, true
from sqlalchemy.orm import Session

import ecb
from invoice_pdf import ParsedInvoice, parse_invoice, pdf_text
from invoice_xml import Issued, IssuedInvoice, NotAnExpense, parse_fattura
from models import ExchangeRate, PurchaseDocument, PurchaseFile, PurchaseLine, SalesInvoice, SalesLine, Supplier

CENT = Decimal("0.01")
MAX_FILE = 15 * 1024 * 1024
WAITING = ("DA_CONTROLLARE", "DA_REGISTRARE")
ISSUED = "Fattura emessa da noi"
NO_RATE = "Non trovo il cambio"
UNKNOWN = "Fornitore non ancora riconosciuto"


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def same_supplier(a: str, b: str) -> bool:
    """«Blue Robotics» e «Blue Robotics Inc.» sono lo stesso fornitore."""
    short, long = sorted((_key(a), _key(b)), key=len)
    return short == long or (len(short) >= 5 and long.startswith(short))


def find_rate(db: Session, currency: str, day: date) -> tuple[Decimal, str] | None:
    """Cambio della BCE alla data del documento; se non si trova, quello della pagina Cambi."""
    if found := ecb.rate_to_eur(currency, day):
        return found[0], f"Cambio BCE del {found[1]}: 1 {currency} = {found[0]} EUR."
    if saved := db.get(ExchangeRate, currency):
        return saved.rate_to_eur, f"Cambio della pagina Cambi, del {saved.ref_date}: 1 {currency} = {saved.rate_to_eur.normalize():f} EUR."
    return None


def _vat(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper()).removeprefix("IT")


def find_supplier(db: Session, name: str, vat: str | None = None) -> Supplier | None:
    """Prima la partita IVA, poi il nome; un nome simile con un'altra partita IVA e un altro fornitore."""
    suppliers = db.query(Supplier).order_by(Supplier.id).all()
    if vat and (found := next((s for s in suppliers if _vat(s.piva) == _vat(vat)), None)):
        return found
    alike = [s for s in suppliers if same_supplier(s.name, name) and not (vat and _vat(s.piva))]
    return next((s for s in alike if _key(s.name) == _key(name)), alike[0] if alike else None)


def _counterparty(db: Session, inv: ParsedInvoice) -> str:
    """Il nome gia usato per quel fornitore (es. «Digi-Key Electronics»), altrimenti quello riconosciuto."""
    if found := find_supplier(db, inv.supplier, inv.supplier_vat):
        return found.name
    for (used,) in db.query(PurchaseDocument.counterparty).distinct().order_by(PurchaseDocument.counterparty):
        if same_supplier(used, inv.supplier):
            return used
    return inv.supplier


def _supplier(db: Session, inv: ParsedInvoice, name: str) -> Supplier:
    """Il fornitore in anagrafica, creato se manca. I campi gia compilati non si toccano."""
    row = find_supplier(db, inv.supplier, inv.supplier_vat)
    if row is None:
        row = Supplier(name=name, note="Creato da una fattura.")
        db.add(row)
    for key, value in {"piva": inv.supplier_vat, **(inv.supplier_data or {})}.items():
        if value and not getattr(row, key):
            setattr(row, key, value)
    db.flush()
    return row


def link_suppliers(db: Session) -> int:
    """Associa le spese senza fornitore: dal file della fattura, oppure dal nome se e gia in anagrafica."""
    done = 0
    for doc in db.query(PurchaseDocument).filter(PurchaseDocument.supplier_id.is_(None)).order_by(PurchaseDocument.id).all():
        file = db.query(PurchaseFile).filter(PurchaseFile.document_id == doc.id, PurchaseFile.content.isnot(None)).order_by(PurchaseFile.id).first()
        try:
            inv = _read(file.content) if file else None
        except (ValueError, NotAnExpense):
            inv = None
        if inv and (inv.number.lower() != (doc.number or "").lower() or not (
                same_supplier(inv.supplier, doc.counterparty) or _key(inv.supplier) == _key(doc.counterparty))):
            inv = None  # corretto a mano: vale quello che ha scritto l'utente
        row = _supplier(db, inv, doc.counterparty) if inv else find_supplier(db, doc.counterparty)
        if row is not None:
            doc.supplier_id, doc.counterparty = row.id, row.name
            done += 1
        db.commit()
    return done


def _existing(db: Session, inv: ParsedInvoice) -> PurchaseDocument | None:
    name = _counterparty(db, inv)
    same = db.query(PurchaseDocument).filter(PurchaseDocument.kind == inv.kind, func.lower(PurchaseDocument.number) == inv.number.lower()).all()
    return next((d for d in same if same_supplier(d.counterparty, name) and d.doc_date.year == inv.doc_date.year), None)


def _lookalike(db: Session, inv: ParsedInvoice) -> PurchaseDocument | None:
    """Stesso fornitore, data e importo ma altro numero: quasi sempre la stessa spesa scritta a mano."""
    name = _counterparty(db, inv)
    same = db.query(PurchaseDocument).filter_by(doc_date=inv.doc_date, kind=inv.kind, currency=inv.currency).order_by(PurchaseDocument.id)
    return next((d for d in same if same_supplier(d.counterparty, name)
                 and sum(l.amount for l in d.lines) + d.extra_cost == inv.total
                 and not db.query(PurchaseFile.id).filter_by(document_id=d.id).first()), None)


def suggest_tags(db: Session, doc: PurchaseDocument) -> None:
    """Categoria e progetto come l'ultima volta per lo stesso articolo; altrimenti quelli del
    fornitore, ma solo se sono sempre stati gli stessi. Le righe gia assegnate non cambiano."""
    past = (db.query(PurchaseLine).join(PurchaseLine.document)
            .filter(func.lower(PurchaseDocument.counterparty) == doc.counterparty.lower(), PurchaseLine.document_id != doc.id,
                    PurchaseLine.category_id.isnot(None), PurchaseLine.project_id.isnot(None))
            .order_by(PurchaseDocument.doc_date.desc(), PurchaseLine.id.desc()).all())
    pairs = {(p.category_id, p.project_id) for p in past}
    for line in doc.lines:
        if line.category_id or line.project_id or line.pn:
            continue
        code = line.mpn or line.description
        seen = next((p for p in past if (p.mpn or p.description) == code), None)
        if seen:
            line.category_id, line.project_id = seen.category_id, seen.project_id
            if seen.pn_use == "ARTICOLO":  # il materiale puo servire ogni volta a una scheda diversa
                line.pn, line.pn_use = seen.pn, seen.pn_use
        elif len(pairs) == 1:
            line.category_id, line.project_id = next(iter(pairs))


def spread_tags(db: Session, doc: PurchaseDocument) -> int:
    """Dopo l'assegnazione di una fattura compila le altre dello stesso fornitore ancora da confermare."""
    others = (db.query(PurchaseDocument).join(PurchaseFile, PurchaseFile.document_id == PurchaseDocument.id)
              .filter(PurchaseFile.status == "DA_CONTROLLARE", PurchaseDocument.id != doc.id,
                      func.lower(PurchaseDocument.counterparty) == doc.counterparty.lower()).order_by(PurchaseDocument.id).all())
    filled = 0
    for other in others:
        before = [(l.category_id, l.project_id) for l in other.lines]
        suggest_tags(db, other)
        filled += before != [(l.category_id, l.project_id) for l in other.lines]
    return filled


def _register(db: Session, inv: ParsedInvoice, received: date, who: str) -> PurchaseDocument:
    rate, note = Decimal(1), None
    if inv.currency != "EUR":
        found = find_rate(db, inv.currency, inv.doc_date)
        if found is None:
            raise ValueError(f"{NO_RATE} {inv.currency}: riprovo al prossimo controllo della posta.")
        rate, note = found
    supplier = _supplier(db, inv, _counterparty(db, inv))
    doc = PurchaseDocument(
        kind=inv.kind, counterparty=supplier.name, supplier_id=supplier.id, number=inv.number, doc_date=inv.doc_date,
        received_date=max(received, inv.doc_date), vat_regime=inv.vat_regime, currency=inv.currency, rate_to_eur=rate,
        note=" ".join(t for t in (inv.note, note) if t) or None, vat_amount=inv.vat_amount,
        extra_cost=inv.extra_cost, declared_net=inv.total, created_by=who)
    doc.lines = [PurchaseLine(line_no=n, **vars(l)) for n, l in enumerate(inv.lines, start=1)]
    db.add(doc)
    db.flush()
    suggest_tags(db, doc)
    return doc


def register_sale(db: Session, inv: IssuedInvoice, file: PurchaseFile, who: str) -> None:
    """Registra una fattura emessa nei Ricavi; lo stesso numero nello stesso anno non entra due volte."""
    file.status, file.document_id = "REGISTRATO", None
    db.flush()  # serve file.id
    same = (db.query(SalesInvoice).filter(SalesInvoice.kind == inv.kind, func.lower(SalesInvoice.number) == inv.number.lower(),
                                          SalesInvoice.doc_date.between(date(inv.doc_date.year, 1, 1), date(inv.doc_date.year, 12, 31))).first())
    rate = Decimal(1)
    if inv.currency != "EUR":
        if (found := find_rate(db, inv.currency, inv.doc_date)) is None:
            file.status = "DA_REGISTRARE"
            raise ValueError(f"{NO_RATE} {inv.currency}: riprovo al prossimo controllo della posta.")
        rate, text = found
        inv.note = " ".join(t for t in (inv.note, text) if t)
    payable = (inv.payable * rate).quantize(CENT)
    if same:
        file.message = f"{ISSUED}: il numero {inv.number} è già nei Ricavi."
        if same.payable != payable:
            warning = f"Il file {file.filename} ha lo stesso numero ma un totale diverso: {payable} EUR."
            if warning not in (same.note or ""):
                same.note = " ".join(t for t in (same.note, warning) if t)
        elif same.file_id is None:
            same.file_id = file.id
        return
    used = {p for (p,) in db.query(SalesLine.project_id).join(SalesLine.invoice).filter(func.lower(SalesInvoice.customer) == inv.customer.lower())}
    project = next(iter(used)) if len(used) == 1 else None  # sempre lo stesso progetto per questo cliente
    db.add(SalesInvoice(kind=inv.kind, customer=inv.customer, number=inv.number, doc_date=inv.doc_date, vat_amount=(inv.vat_amount * rate).quantize(CENT),
                        payable=payable, due_date=inv.due_date, collected=Decimal(0), note=inv.note, file_id=file.id, created_by=who,
                        lines=[SalesLine(description=l.description, qty=l.qty, amount=(l.amount * rate).quantize(CENT), project_id=project) for l in inv.lines]))
    file.message = f"{ISSUED}: registrata nei Ricavi."


def store_file(db: Session, *, filename: str, content: bytes | None, source: str, received: date, who: str,
               sender: str | None = None, subject: str | None = None, document: PurchaseDocument | None = None,
               unique: str = "", only_known: bool = False) -> PurchaseFile | None:
    """Conserva il file e, se e una fattura riconosciuta, la registra. Lo stesso file non entra due volte.
    Con only_known un file che non si riconosce come spesa non viene conservato e si restituisce None."""
    if content is not None and len(content) > MAX_FILE:
        content, unique, problem = None, unique or filename, "File troppo grande: oltre 15 MB."
    else:
        problem = None if content is not None else "La mail non ha un allegato: forse la fattura si scarica da un link."
    sha = hashlib.sha256(content if content is not None else f"{source}|{unique}".encode()).hexdigest()
    row = db.query(PurchaseFile).filter_by(sha256=sha).first()
    # solo un caricamento a mano riapre un file scartato: posta e cartella lo ripresenterebbero sempre
    if row is not None and (row.status != "SCARTATO" or source != "MANUALE") and (document is None or row.document_id == document.id):
        return row
    if row is not None and row.document_id is not None:
        raise ValueError("Questo file è già collegato a un altro documento.")
    if row is None:
        row = PurchaseFile(sha256=sha, filename=(filename or "allegato")[:255], content=content, source=source,
                           sender=(sender or "")[:300] or None, subject=(subject or "")[:300] or None, received_date=received)
        db.add(row)
    row.status, row.message = "DA_REGISTRARE", problem
    if document is not None:
        row.document_id, row.status = document.id, "REGISTRATO"
    elif content is not None:
        _recognise(db, row, content, who)
        if only_known and (row.status == "SCARTATO" or (row.status == "DA_REGISTRARE" and (row.message or UNKNOWN).startswith(UNKNOWN))):
            db.rollback()
            return None
    db.commit()
    return row


def _read(content: bytes) -> ParsedInvoice | None:
    start = content[:1024].lstrip(b"\xef\xbb\xbf \r\n\t")
    if start.startswith(b"%PDF"):
        return parse_invoice(pdf_text(content))
    if start.startswith(b"<"):
        return parse_fattura(content)
    try:  # testo copiato dalla pagina di una fattura
        return parse_invoice(content.decode("utf-8")) if len(content) < 200_000 else None
    except UnicodeDecodeError:
        return None


def _recognise(db: Session, row: PurchaseFile, content: bytes, who: str) -> None:
    try:
        inv = _read(content)
        if inv is None:
            row.message = f"{UNKNOWN}: da registrare a mano."
        elif found := _existing(db, inv):
            row.document_id, row.status, row.message = found.id, "REGISTRATO", "Collegato alla fattura già registrata."
        elif found := _lookalike(db, inv):
            row.document_id, row.status = found.id, "DA_CONTROLLARE"
            row.message = f"Stessa data e stesso importo del file, che però ha il numero {inv.number}: correggilo da Modifica dati."
        else:
            with db.begin_nested():
                doc = _register(db, inv, row.received_date, who)
                row.received_date = doc.received_date
            row.document_id, row.status, row.message = doc.id, "DA_CONTROLLARE", None
    except Issued as e:
        try:
            register_sale(db, e.invoice, row, who)
        except ValueError as problem:
            row.message = str(problem)
    except NotAnExpense as e:
        row.status, row.message = "SCARTATO", str(e)
    except ValueError as e:
        row.message = str(e)
    if row.received_date == date.min:  # dalla cartella non si sa quando e arrivata
        row.received_date = date.today()


def retry_waiting(db: Session, *reasons: str) -> int:
    """Rilegge i file in attesa per questi motivi, o tutti se non indicati: dopo un aggiornamento un fornitore puo essere riconosciuto."""
    if not reasons:  # prima dei Ricavi le fatture emesse venivano scartate
        for row in db.query(PurchaseFile).filter(PurchaseFile.status == "SCARTATO", PurchaseFile.content.isnot(None),
                                                 PurchaseFile.message == "Fattura emessa da noi, non una spesa.").order_by(PurchaseFile.id).all():
            row.status = "DA_REGISTRARE"
            _recognise(db, row, row.content, "posta")
            db.commit()
    waiting = db.query(PurchaseFile).filter(
        PurchaseFile.status == "DA_REGISTRARE", PurchaseFile.content.isnot(None),
        or_(*(PurchaseFile.message.startswith(r) for r in reasons)) if reasons else true()).order_by(PurchaseFile.id).all()
    for row in waiting:
        _recognise(db, row, row.content, "posta")
        db.commit()
    return sum(r.status != "DA_REGISTRARE" for r in waiting)
