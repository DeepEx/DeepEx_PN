"""Fatture elettroniche e cartella dei documenti. Dati inventati."""
import os
import time
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from test_costs import ctx, login  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

import folder_reader
from invoice_pdf import parse_invoice
from invoice_xml import NotAnExpense, parse_fattura
from models import PurchaseDocument, PurchaseFile, PurchaseLine, PurchaseTag, Supplier
from purchase_inbox import link_suppliers, retry_waiting
from purchases import doc_eur
from test_inbox import TEXT, fake_pdf, files, pdf  # noqa: F401
from test_purchases import create, shop  # noqa: F401

OWN, SELLER = "01234567890", "09876543210"


@pytest.fixture(autouse=True)
def own_vat(monkeypatch):
    monkeypatch.setenv("PN_COMPANY_VAT", "IT" + OWN)


def row(text, total, rate="22.00", qty=None, code=None):
    return ("<DettaglioLinee>" + (f"<CodiceArticolo><CodiceValore>{code}</CodiceValore></CodiceArticolo>" if code else "")
            + f"<Descrizione>{text}</Descrizione>" + (f"<Quantita>{qty}</Quantita>" if qty else "")
            + f"<PrezzoUnitario>1</PrezzoUnitario><PrezzoTotale>{total}</PrezzoTotale><AliquotaIVA>{rate}</AliquotaIVA></DettaglioLinee>")


def xml(rows, summary, kind="TD01", seller=SELLER, buyer=OWN, number="FT 1/26", extra="", name="<Denominazione>Officina Prova S.r.l.</Denominazione>"):
    def party(vat, who):
        return f"<DatiAnagrafici><IdFiscaleIVA><IdPaese>IT</IdPaese><IdCodice>{vat}</IdCodice></IdFiscaleIVA><Anagrafica>{who}</Anagrafica></DatiAnagrafici>"
    totals = "".join(f"<DatiRiepilogo><ImponibileImporto>{n}</ImponibileImporto><Imposta>{v}</Imposta></DatiRiepilogo>" for n, v in summary)
    return (f'<?xml version="1.0" encoding="UTF-8"?><ns2:FatturaElettronica xmlns:ns2="urn:x" versione="FPR12"><FatturaElettronicaHeader>'
            f"<CedentePrestatore>{party(seller, name)}</CedentePrestatore><CessionarioCommittente>{party(buyer, '<Denominazione>Noi</Denominazione>')}</CessionarioCommittente>"
            f"</FatturaElettronicaHeader><FatturaElettronicaBody><DatiGenerali><DatiGeneraliDocumento><TipoDocumento>{kind}</TipoDocumento><Divisa>EUR</Divisa>"
            f"<Data>2026-03-20</Data><Numero>{number}</Numero>{extra}</DatiGeneraliDocumento></DatiGenerali><DatiBeniServizi>{''.join(rows)}{totals}</DatiBeniServizi>"
            f"</FatturaElettronicaBody></ns2:FatturaElettronica>").encode()


SIMPLE = xml([row("Piastra", "100.00", qty="2.00000000", code="A1"), row("Rif. DDT 12", "0.00")], [("100.00", "22.00")])


ISSUED = xml([row("Consulenza", "200.00")], [("200.00", "44.00")], seller=OWN, buyer=SELLER, number="1/001")


def test_plain_invoice():
    inv = parse_fattura(SIMPLE)
    assert (inv.supplier, inv.number, inv.doc_date, inv.total, inv.vat_amount, inv.kind, inv.supplier_vat) == \
        ("Officina Prova S.r.l.", "FT 1/26", date(2026, 3, 20), 100, 22, "FATTURA", SELLER)
    (l,), = [inv.lines]
    assert (l.description, l.qty, l.amount, l.supplier_code) == ("Piastra", 2, 100, "A1")


def test_courier_import_vat_is_not_a_cost():
    inv = parse_fattura(xml([row("1234567890 Oneri Doganali - DAZIO", "9.33", "0.00"), row("Oneri Doganali - IVA", "136.69", "0.00"), row("DUTY TAX PROCESSING", "16.00")],
                            [("146.02", "0.00"), ("16.00", "3.52")]))
    assert (inv.total, inv.vat_amount, len(inv.lines)) == (Decimal("25.33"), Decimal("140.21"), 2)
    assert "Spedizione 1234567890" in inv.note and "136.69" in inv.note


def test_professional_fund_and_rounding():
    fund = "<DatiCassaPrevidenziale><ImportoContributoCassa>4.00</ImportoContributoCassa></DatiCassaPrevidenziale>"
    inv = parse_fattura(xml([row("Parcella", "100.00")], [("104.00", "22.88")], extra=fund, name="<Nome>Ada</Nome><Cognome>Prova</Cognome>"))
    assert (inv.extra_cost, inv.total, inv.supplier) == (4, 104, "Ada Prova")
    inv = parse_fattura(xml([row("A", "10.004"), row("B", "10.004")], [("20.01", "4.40")]))
    assert [l.amount for l in inv.lines] == [10, 10, Decimal("0.01")]
    assert parse_fattura(xml([row("Reso", "5.00")], [("5.00", "1.10")], kind="TD04")).kind == "NOTA_CREDITO"


def test_other_xml_files():
    assert parse_fattura(b"<altro/>") is None
    for data in (b"<x:FileMetadati xmlns:x='u'/>", ISSUED, xml([], [], kind="TD18", seller=SELLER)):
        with pytest.raises(NotAnExpense):
            parse_fattura(data)


@pytest.mark.parametrize("data", [
    b"<rotto", b"<!DOCTYPE a [<!ENTITY b 'c'>]><FatturaElettronica/>", SIMPLE.replace(b"2026-03-20", b"ieri"), SIMPLE.replace(OWN.encode(), b"11111111111"),
    SIMPLE.replace(b"TD01", b"TD99"), SIMPLE.replace(b"<ImponibileImporto>100", b"<ImponibileImporto>101"), SIMPLE.replace(b"100.00", b"NaN"),
    SIMPLE.replace(b"</FatturaElettronicaBody>", b"</FatturaElettronicaBody><FatturaElettronicaBody/>"), b"<FatturaElettronica/>"])
def test_doubtful_xml_is_refused(data):
    with pytest.raises(ValueError):
        parse_fattura(data)


def test_own_vat_is_required(monkeypatch):
    monkeypatch.delenv("PN_COMPANY_VAT")
    with pytest.raises(ValueError, match="PN_COMPANY_VAT"):
        parse_fattura(SIMPLE)


def put(root, name, data, age=3600):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (time.time() - age,) * 2)


def scan(engine, root, st):
    with Session(engine) as db:
        return folder_reader.check_folder(db, root, st)


def test_folder(shop, fake_pdf, tmp_path, monkeypatch):
    c, e = shop
    with Session(e) as db:
        db.add(Supplier(name="Officina", piva="IT " + SELLER))
        db.commit()
    put(tmp_path, "acquisto/a.xml", SIMPLE)
    put(tmp_path, "acquisto/copia.pdf", pdf("la stessa fattura"))
    put(tmp_path, "acquisto/a_MT_001.xml", b"<FileMetadati/>")
    put(tmp_path, "vendita/v.xml", ISSUED)
    put(tmp_path, "estere/dk.pdf", pdf(TEXT))
    put(tmp_path, "estere/dk copia.pdf", pdf(TEXT))
    put(tmp_path, "estere/ignoto.pdf", pdf("estratto conto"))
    put(tmp_path, "estere/in copia.pdf", pdf(TEXT.replace("900000001", "900000002")), age=1)
    put(tmp_path, "estere/dhl.zip", b"PK")
    put(tmp_path, "@Recycle/x.xml", xml([row("X", "1.00")], [("1.00", "0.22")], number="99"))
    st = folder_reader.State()
    assert scan(e, tmp_path, st) == 3
    assert [f[:2] for f in files(e)] == [("a.xml", "DA_CONTROLLARE"), ("dk copia.pdf", "DA_CONTROLLARE"), ("v.xml", "REGISTRATO")]
    assert set(st.unread) == {"estere/ignoto.pdf", "estere/dhl.zip"} and st.error is None
    with Session(e) as db:
        docs = db.query(PurchaseDocument).order_by(PurchaseDocument.id).all()
        assert [(d.counterparty, d.received_date) for d in docs] == [("Officina", date(2026, 3, 20)), ("DigiKey", date(2026, 12, 30))]
        assert doc_eur(docs[0]) == 100 and docs[0].supplier_id
    assert scan(e, tmp_path, st) == 0 and scan(e, tmp_path, folder_reader.State()) == 0  # anche dopo un riavvio
    monkeypatch.setenv("PN_FOLDER", str(tmp_path))
    monkeypatch.setattr(folder_reader, "state", st)
    page = c.get("/purchases").text
    assert "non registrati: 2" in page and "ignoto.pdf" in page
    os.utime(tmp_path / "estere/in copia.pdf", (time.time() - 3600,) * 2)
    assert scan(e, tmp_path, st) == 1  # finita la copia, entra
    assert scan(e, tmp_path / "manca", st) == 0 and "non leggibile" in c.get("/purchases").text


def test_discarded_file_does_not_come_back(shop, fake_pdf, tmp_path):
    c, e = shop
    bad = pdf(TEXT.replace("5,021.02", "1.00"))  # fornitore noto, conti sbagliati: va mostrato
    put(tmp_path, "dk.pdf", bad)
    assert scan(e, tmp_path, folder_reader.State()) == 1
    with Session(e) as db:
        fid = db.query(PurchaseFile).one().id
    c.post(f"/purchases/files/{fid}/discard")
    scan(e, tmp_path, folder_reader.State())
    assert files(e)[0][1] == "SCARTATO"
    c.post("/purchases/files", files=[("files", ("dk.pdf", bad))])
    assert files(e)[0][1] == "DA_REGISTRARE"


def test_xml_matches_an_expense_written_by_hand(shop):
    c, e = shop
    with Session(e) as db:
        db.add(Supplier(name="Fabbro", piva=SELLER))
        db.commit()
    doc_id = create(c, counterparty="Fabbro", number="ft 1/26", line_description="x", declared_net="100", doc_date="2026-03-20", received_date="")
    c.post("/purchases/files", files=[("files", ("a.xml", SIMPLE)), ("files", ("v.xml", ISSUED))])
    assert files(e) == [("a.xml", "REGISTRATO", doc_id), ("v.xml", "REGISTRATO", None)]


def test_waiting_files_are_read_again_after_a_fix(shop, monkeypatch):
    c, e = shop
    monkeypatch.setenv("PN_COMPANY_VAT", "99999999999")
    c.post("/purchases/files", files=[("files", ("a.xml", SIMPLE))])
    assert files(e)[0][1] == "DA_REGISTRARE"
    monkeypatch.setenv("PN_COMPANY_VAT", OWN)
    with Session(e) as db:
        assert retry_waiting(db) == 1


def test_digikey_triangular_sale():
    assert parse_invoice(TEXT.replace("ART. 138 E ALL'ART. 194", "ART. 141 E ALL'ART. 197")).vat_regime == "UE_BENI"


SEAT = "</DatiAnagrafici><Sede><Indirizzo>Via Prova</Indirizzo><NumeroCivico>1</NumeroCivico><CAP>00100</CAP><Comune>Roma</Comune><Nazione>IT</Nazione></Sede></CedentePrestatore>"


def with_seat(data):
    return data.replace(b"</DatiAnagrafici></CedentePrestatore>", SEAT.encode())


def suppliers(engine):
    with Session(engine) as db:
        return [(s.name, s.piva, s.indirizzo) for s in db.query(Supplier).order_by(Supplier.id)]


def test_supplier_is_created_once_and_shows_its_spending(shop):
    c, e = shop
    other = with_seat(SIMPLE.replace(b"FT 1/26", b"FT 2/26").replace(b"Officina Prova S.r.l.", b"OFFICINA NUOVO NOME"))
    c.post("/purchases/files", files=[("files", ("a.xml", with_seat(SIMPLE))), ("files", ("b.xml", other))])
    assert suppliers(e) == [("Officina Prova S.r.l.", SELLER, "Via Prova 1")]
    with Session(e) as db:
        sid = db.query(Supplier).one().id
    page = c.get(f"/suppliers/{sid}").text
    assert "FT 1/26" in page and "FT 2/26" in page and "200" in page
    assert f'href="/suppliers/{sid}"' in c.get("/purchases/1").text


def test_supplier_data_written_by_hand_is_kept(shop):
    c, e = shop
    with Session(e) as db:
        db.add_all([Supplier(name="Officina Prova", piva="11111111111"), Supplier(name="Officina Prova srl", indirizzo="Via Mia")])
        db.commit()
    c.post("/purchases/files", files=[("files", ("a.xml", with_seat(SIMPLE)))])
    assert suppliers(e) == [("Officina Prova", "11111111111", None), ("Officina Prova srl", SELLER, "Via Mia")]


def test_old_expenses_get_their_supplier(shop):
    c, e = shop
    c.post("/purchases/files", files=[("files", ("a.xml", with_seat(SIMPLE)))])
    create(c, counterparty="Imposte", number="", kind="ALTRO", line_description="x", declared_net="5")
    with Session(e) as db:
        db.query(PurchaseDocument).update({"supplier_id": None})
        db.query(Supplier).delete()
        db.commit()
        assert link_suppliers(db) == 1 and link_suppliers(db) == 0
        assert [bool(d.supplier_id) for d in db.query(PurchaseDocument).order_by(PurchaseDocument.id)] == [True, False]
    assert suppliers(e) == [("Officina Prova S.r.l.", SELLER, "Via Prova 1")]


def test_one_assignment_fills_the_other_invoices(shop):
    c, e = shop
    names = [SIMPLE.replace(b"FT 1/26", f"FT {n}/26".encode()) for n in (1, 2, 3)]
    other = SIMPLE.replace(b"Officina Prova S.r.l.", b"Altro Fornitore").replace(SELLER.encode(), b"55555555555")
    c.post("/purchases/files", files=[("files", (f"{n}.xml", d)) for n, d in enumerate([*names, other])])
    with Session(e) as db:
        cat = db.query(PurchaseTag).filter_by(kind="CATEGORIA").order_by(PurchaseTag.id).all()
        project = db.query(PurchaseTag).filter_by(kind="PROGETTO").first().id
        lines = [l.id for l in db.query(PurchaseLine).order_by(PurchaseLine.document_id)]
        db.get(PurchaseLine, lines[2]).category_id = cat[1].id  # gia scelta a mano: non si tocca
        cat = cat[0].id
        db.commit()
    assert "già assegnate" not in c.get("/purchases").text
    r = c.post("/purchases/1/assign", data={f"category_{lines[0]}": cat, f"project_{lines[0]}": project, "confirm": "1"}, follow_redirects=False)
    assert r.headers["location"].startswith("/purchases?msg=")
    with Session(e) as db:
        done = [(l.category_id == cat, l.project_id) for l in db.query(PurchaseLine).order_by(PurchaseLine.document_id)]
    assert done == [(True, project), (True, project), (False, None), (False, None)]
    assert [f[1] for f in files(e)] == ["REGISTRATO"] + ["DA_CONTROLLARE"] * 3
    assert "Conferma le 1 già assegnate" in c.get("/purchases").text
    c.post("/purchases/confirm-assigned")
    assert [f[1] for f in files(e)] == ["REGISTRATO"] * 2 + ["DA_CONTROLLARE"] * 2
