"""Posta e file in arrivo. Fattura inventata con la stessa struttura di testo di quelle DigiKey."""
import imaplib
from datetime import date
from decimal import Decimal
from email.message import EmailMessage

import pytest
from sqlalchemy.orm import Session

from test_costs import ctx, login  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

import mailbox_reader
import purchase_inbox
from invoice_pdf import parse_invoice, pdf_text
from models import MailState, PurchaseDocument, PurchaseFile, PurchaseLine
from test_purchases import assign, create, lines, shop, tag  # noqa: F401

TEXT = """N. fattura: 900000001
Ordine di vendita completato EUR €
INTERNET 29-Dec-2026 30-Dec-2026 30-Dec-2026
1 3 0 3 PART: X-1-ND 
MFG : Acme (VA) 
NS-PID: MPN-1 S-PID: N/A
DESC: CAP TEST 50V 1.00500 3.02
COO : THAILAND 
2 5 0 5 PART: X-2-ND 
CUST: C1 C2 
MFG : Acme 
NS-PID: MPN 2 S-PID: N/A
DESC: TERMINAL TEST 1,000.00000 5,000.00
PARTITA IVA DIGI-KEY: DE239975861
Page 1 of 2
5,003.02
5,003.02
5,021.02
* IN BASE ALL'ART. 138 E ALL'ART. 194
"""
CFG = {"host": "x", "user": "fatture@example.test", "password": "synthetic"}


@pytest.fixture()
def fake_pdf(monkeypatch):
    """Il contenuto dopo %PDF fa da testo estratto."""
    monkeypatch.setattr(purchase_inbox, "pdf_text", lambda data: data.decode()[4:])


def pdf(text=TEXT):
    return b"%PDF" + text.encode()


def mail(*files, sender="a@example.test", subject="Fattura"):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = sender, subject, "Wed, 30 Dec 2026 18:10:00 +0100"
    m.set_content("testo")
    for name, data in files:
        m.add_attachment(data, maintype="application", subtype="pdf" if name.endswith("pdf") else "octet-stream", filename=name)
    return m.as_bytes()


class Box:
    """Casella finta: accetta solo i comandi che non modificano niente."""
    def __init__(self, messages, validity=7):
        self.messages, self.validity = messages, validity

    def select(self, name, readonly=False):
        assert name == "INBOX" and readonly
        return "OK", [b"1"]

    def response(self, _):
        return "UIDVALIDITY", [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            first = int(args[1].split()[1].split(":")[0])
            hits = [u for u in self.messages if u >= first] or list(self.messages)[-1:]  # «N:*» rende sempre l'ultimo
            return "OK", [" ".join(map(str, hits)).encode()]
        assert command == "FETCH" and args[1] in ("(RFC822.SIZE)", "(BODY.PEEK[])")
        raw = self.messages[int(args[0])]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [b"1 (UID %s RFC822.SIZE %d)" % (args[0].encode(), len(raw))]
        return "OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"]

    def logout(self):
        pass


def check(engine, messages, **kw):
    with Session(engine) as db:
        return mailbox_reader.check_mail(db, CFG, lambda cfg: Box(messages, **kw))


def files(engine):
    with Session(engine) as db:
        return [(f.filename, f.status, f.document_id) for f in db.query(PurchaseFile).order_by(PurchaseFile.id)]


def test_parse_invoice():
    inv = parse_invoice(TEXT)
    assert (inv.number, inv.doc_date, inv.extra_cost, inv.total) == ("900000001", date(2026, 12, 30), 18, Decimal("5021.02"))
    a, b = inv.lines
    assert (a.supplier_code, a.mpn, a.manufacturer, a.customer_ref, a.qty, a.amount) == ("X-1-ND", "MPN-1", "Acme", None, 3, Decimal("3.02"))
    assert (b.mpn, b.customer_ref, b.amount) == ("MPN 2", "C1 C2", 5000)
    assert parse_invoice("Altro fornitore") is None


@pytest.mark.parametrize("old,new", [("3.02\nCOO", "9.02\nCOO"), ("5,003.02\n5,003.02", "5,000.00\n5,003.02"), ("2 5 0 5 PART", "3 5 0 5 PART"),
                                     ("ART. 138", "ART. 1"), ("N. fattura", "Fattura"), ("DESC: CAP", "CAP")])
def test_parse_refuses_doubtful_invoices(old, new):
    with pytest.raises(ValueError):
        parse_invoice(TEXT.replace(old, new))


def test_broken_pdf_is_an_error_not_a_crash():
    with pytest.raises(ValueError, match="illeggibile"):
        pdf_text(b"%PDF-1.4 non e un pdf")


def test_mail_registers_once_and_waits_for_confirmation(shop, fake_pdf):
    c, e = shop
    box = {1: mail(("inv.pdf", pdf())), 2: mail(("altro.pdf", pdf("Altro")), sender="b@example.test"), 3: mail()}
    assert check(e, box) == 3
    assert check(e, box) == 0  # il server rende comunque l'ultimo messaggio
    assert [f[:2] for f in files(e)] == [("inv.pdf", "DA_CONTROLLARE"), ("altro.pdf", "DA_REGISTRARE"), ("mail senza allegato", "DA_REGISTRARE")]
    assert check(e, box, validity=8) == 3 and len(files(e)) == 4  # casella ricreata: gli stessi file non si duplicano
    with Session(e) as db:
        doc, = db.query(PurchaseDocument).all()
        assert (doc.counterparty, doc.extra_cost, doc.received_date, doc.created_by) == ("DigiKey", 18, date(2026, 12, 30), "posta")
        doc_id = doc.id
    page = c.get("/purchases").text
    assert "Registrata, da confermare" in page and "non ancora riconosciuto" in page and "non ha un allegato" in page
    assert page.count(">Scarica<") == 1  # solo il PDF non riconosciuto, non la mail senza allegato
    assert "Conferma" in c.get(f"/purchases/{doc_id}").text
    c.post(f"/purchases/{doc_id}/confirm")
    assert files(e)[0][1] == "REGISTRATO"


def test_known_invoice_gets_the_file_attached(shop, fake_pdf):
    c, e = shop
    doc_id = create(c, counterparty="Digi-Key Electronics", number="900000001", line_description="x", declared_net="1")
    check(e, {1: mail(("inv.pdf", pdf()))})
    assert files(e) == [("inv.pdf", "REGISTRATO", doc_id)]


def test_same_date_and_total_with_another_number_is_not_duplicated(shop, fake_pdf):
    c, e = shop
    doc_id = create(c, counterparty="DigiKey", number="ORDINE-1", line_description="x", declared_net="5021,02")
    second = TEXT.replace("900000001", "900000002")
    check(e, {1: mail(("inv.pdf", pdf())), 2: mail(("inv2.pdf", pdf(second)))})
    assert files(e)[0] == ("inv.pdf", "DA_CONTROLLARE", doc_id)
    assert files(e)[1][2] not in (None, doc_id)  # il posto del PDF e preso: questa e un'altra fattura
    assert "900000001: correggilo" in c.get(f"/purchases/{doc_id}").text and "Possibile doppione" in c.get("/purchases").text


def test_signature_images_are_ignored():
    def parts(*items):
        m = EmailMessage()
        m.set_content("testo")
        for name, size, cid in items:
            kind = ("application", "pdf") if name.endswith("pdf") else ("image", "png")
            m.add_attachment(b"x" * size, maintype=kind[0], subtype=kind[1], filename=name, **({"cid": "<a@b>"} if cid else {}))
        return [n for n, _ in mailbox_reader.attachments(m)]
    assert parts(("logo.png", 90_000, False), ("f.pdf", 10, False)) == ["f.pdf"]
    assert parts(("firma.png", 90_000, True), ("icona.png", 900, False)) == []
    assert parts(("scontrino.png", 90_000, False), ("foto.png", 900_000, True)) == ["scontrino.png", "foto.png"]


def test_tags_follow_previous_purchases(shop, fake_pdf):
    c, e = shop
    check(e, {1: mail(("a.pdf", pdf()))})
    (_, _, first), = files(e)
    cat, other, rnd = tag(e, "Componenti e materiali"), tag(e, "Attrezzatura"), tag(e, "R&D")
    a, b = [l[0] for l in lines(e, first)]
    assign(c, first, {a: {"category": cat, "project": rnd, "pn": "EUR10"}, b: {"category": cat, "project": rnd, "pn": "ASM", "use": "MATERIALE"}})
    second = TEXT.replace("900000001", "900000002").replace("MPN 2", "MPN 3")
    check(e, {1: b"", 2: mail(("b.pdf", pdf(second)))})
    doc2 = files(e)[1][2]
    with Session(e) as db:
        assert [(l.category_id, l.project_id, l.pn) for l in db.get(PurchaseDocument, doc2).lines] == [(cat, rnd, "EUR10"), (cat, rnd, None)]
    x, y = [l[0] for l in lines(e, doc2)]
    assign(c, doc2, {x: {"category": other, "project": rnd}, y: {"category": cat, "project": rnd}})
    third = create(c, counterparty="DigiKey", number="N3", line_description="Mai visto", declared_net="5")
    with Session(e) as db:  # fornitore usato per cose diverse: non si indovina
        assert db.query(PurchaseLine).filter_by(document_id=third).one().category_id is None


def test_connection_error_is_shown_and_recovers(shop, monkeypatch):
    c, e = shop
    monkeypatch.setenv("PN_MAIL_USER", CFG["user"])
    monkeypatch.setenv("PN_MAIL_PASSWORD", "synthetic")

    def refuse(cfg):
        raise imaplib.IMAP4.error(b"LOGIN failed synthetic")

    def unreachable(cfg):
        raise OSError("dns")
    for opener, text in ((refuse, "Accesso rifiutato"), (unreachable, "non raggiungibile")):
        with Session(e) as db:
            mailbox_reader.check_mail(db, CFG, opener)
        assert text in c.get("/purchases").text
    check(e, {})
    assert "Posta letta 0 min fa" in c.get("/purchases").text
    monkeypatch.delenv("PN_MAIL_PASSWORD")
    assert mailbox_reader.start(None) is False


def test_one_bad_mail_does_not_stop_the_others(shop, fake_pdf, monkeypatch):
    _, e = shop
    real = mailbox_reader.attachments
    monkeypatch.setattr(mailbox_reader, "attachments", lambda m: 1 / 0 if m["subject"] == "rotta" else real(m))
    assert check(e, {1: mail(subject="rotta"), 2: mail(("inv.pdf", pdf()))}) == 2
    assert [f[:2] for f in files(e)] == [("mail non leggibile", "DA_REGISTRARE"), ("inv.pdf", "DA_CONTROLLARE")]
    with Session(e) as db:
        assert db.query(MailState).one().last_uid == 2


def test_upload_register_attach_download_discard(shop, fake_pdf):
    c, e = shop
    r = c.post("/purchases/files", files=[("files", ("inv.pdf", pdf()))], follow_redirects=False)
    doc_id = files(e)[0][2]
    assert r.headers["location"].startswith(f"/purchases/{doc_id}?")
    c.post("/purchases/files", files=[("files", ("scontrino.jpg", b"jpg")), ("files", ("b.pdf", pdf("Altro")))])
    with Session(e) as db:
        ids = [f.id for f in db.query(PurchaseFile).order_by(PurchaseFile.id)]
    assert "scontrino.jpg" in c.get(f"/purchases/new?file={ids[1]}").text
    made = create(c, line_description="Taxi", declared_net="20", file=str(ids[1]))
    assert files(e)[1] == ("scontrino.jpg", "REGISTRATO", made)
    d = c.get(f"/purchases/files/{ids[1]}")
    assert d.content == b"jpg" and d.headers["content-disposition"].startswith("attachment")
    c.post(f"/purchases/files/{ids[2]}/discard")
    assert files(e)[2][1] == "SCARTATO"
    c.post("/purchases/files", data={"document": str(made)}, files=[("files", ("c.pdf", b"%PDFc"))])
    assert files(e)[3] == ("c.pdf", "REGISTRATO", made)
    err = c.post("/purchases/files", data={"document": str(made)}, files=[("files", ("inv.pdf", pdf()))]).text
    assert "già collegato" in err
    c.post(f"/purchases/{doc_id}/delete")
    assert files(e)[0] == ("inv.pdf", "DA_REGISTRARE", None)


def test_files_need_login(ctx):
    c, _ = ctx
    assert c.get("/purchases/files/1", follow_redirects=False).headers["location"] == "/login"
    for path in ("/purchases/files", "/purchases/files/1/discard", "/purchases/mail/check", "/purchases/1/confirm"):
        assert c.post(path, follow_redirects=False).headers["location"] == "/login"
