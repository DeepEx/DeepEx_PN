"""Fatture e spese. Solo dati inventati: il repository e pubblico."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from test_costs import add_rate, ctx, login  # noqa: F401  (ctx e la fixture)
from models import Abbreviation, PartNumber, PurchaseDocument, PurchaseLine, PurchaseTag
from purchase_import import parse_order_table
from purchases import line_eur, pn_purchases, seed_tags, td18_deadline

HEAD = "Indice\tCodice componente DigiKey\tCodice produttore\tProduttore\tDescrizione\tRiferimento cliente\tQuantità\tOrdine arretrato\tPrezzo unitario\tPrezzo totale\n"
TABLE = (HEAD + "1\tX-1-ND\tMPN-1\tAcme\tCAP TEST\tC1 C2\t10\t0\t0,06300 €\t0,63 €\n"
         "2\tX-2-ND\tMPN-2\tAcme\tTERMINAL TEST\t\t35\t0\t2,18900 €\t76,62 €\n"
         "\t\t\t\t\t\t\t\tTotale parziale\t77,25 €")
BASE = {"kind": "FATTURA", "vat_regime": "UE_BENI", "counterparty": "Distributore", "number": "INV-1",
        "doc_date": "2026-12-30", "received_date": "2026-12-30", "currency": "EUR"}


@pytest.fixture()
def shop(ctx):
    client, engine = ctx
    with Session(engine) as db:
        seed_tags(db)
    login(client)
    return client, engine


def create(client, status=303, **values):
    r = client.post("/purchases/new", data={**BASE, **values}, follow_redirects=False)
    assert r.status_code == status, r.text
    return int(r.headers["location"].rsplit("/", 1)[1]) if status == 303 else r.text


def tag(engine, name):
    with Session(engine) as db:
        return db.query(PurchaseTag).filter_by(name=name).one().id


def lines(engine, doc_id):
    with Session(engine) as db:
        return [(l.id, l.qty, l.amount, l.pn, l.pn_use) for l in db.get(PurchaseDocument, doc_id).lines]


def assign(client, doc_id, rows, status=303, **extra):
    data = dict(extra)
    for lid, values in rows.items():
        data |= {f"category_{lid}": "", f"destination_{lid}": "", f"pn_{lid}": "", f"use_{lid}": "ARTICOLO"}
        data |= {f"{k}_{lid}": v for k, v in values.items()}
    r = client.post(f"/purchases/{doc_id}/assign", data=data, follow_redirects=False)
    assert r.status_code == status, r.text
    return r


def test_parse_digikey_table():
    a, b = parse_order_table(TABLE)
    assert (a.supplier_code, a.mpn, a.customer_ref, a.qty, a.amount) == ("X-1-ND", "MPN-1", "C1 C2", 10, Decimal("0.63"))
    assert (b.customer_ref, b.amount) == (None, Decimal("76.62"))  # 76,615 arrotondato dal distributore


@pytest.mark.parametrize("old,new,message", [
    ("77,25", "80,00", "totale parziale"), ("76,62", "66,62", "prezzo unitario"),
    ("35\t0", "35\t5", "arretrato"), (HEAD, "", "intestazione"), ("35\t0", "tanti\t0", "non numerico"),
])
def test_parse_rejects_what_does_not_add_up(old, new, message):
    with pytest.raises(ValueError, match=message):
        parse_order_table(TABLE.replace(old, new))


def test_create_from_paste_and_page(shop):
    c, e = shop
    doc_id = create(c, pasted=TABLE, declared_net="77,25")
    page = c.get(f"/purchases/{doc_id}").text
    assert "TERMINAL TEST" in page and "2 righe senza categoria" in page
    assert "2027-01-15" in page and "imponibile scritto è" not in page
    assert "77.25" in c.get("/purchases?year=2026").text
    assert "INV-1" not in c.get("/purchases?year=2026&q=nulla").text


def test_errors_keep_the_form_and_save_nothing(shop):
    c, e = shop
    assert "CAP TEST" in create(c, 400, pasted=TABLE.replace("77,25", "1,00"))
    create(c, 400)                                                            # nessuna riga
    create(c, 400, pasted=TABLE, number="")                                   # fattura senza numero
    create(c, 400, pasted=TABLE, currency="USD")                              # cambio sconosciuto
    create(c, 400, line_description="x", declared_net="1,005")                # tre decimali
    create(c, 400, line_description="x", declared_net="9", doc_date="ieri")
    with Session(e) as db:
        assert db.query(PurchaseDocument).count() == 0


def test_duplicate_is_refused(shop):
    c, _ = shop
    first = create(c, pasted=TABLE)
    assert "già registrato" in create(c, 400, pasted=TABLE, counterparty="DISTRIBUTORE", number="inv-1")
    create(c, pasted=TABLE, doc_date="2025-12-30")  # altro anno: la numerazione riparte
    r = c.post(f"/purchases/{first}/edit", data={**BASE, "note": "ok"}, follow_redirects=False)
    assert r.status_code == 303  # non e il duplicato di se stesso


def test_mismatch_is_shown(shop):
    c, _ = shop
    assert "imponibile scritto è" in c.get(f"/purchases/{create(c, pasted=TABLE, declared_net='90')}").text


def test_shipping_and_currency_are_spread(shop):
    c, e = shop
    add_rate(e)  # 1 USD = 0,8 EUR
    doc_id = create(c, line_description="Scheda", declared_net="110", extra_cost="10", currency="usd")
    c.post(f"/purchases/{doc_id}/lines", data={"description": "Altro", "qty": "4", "amount": "300"})
    add = c.post("/admin/rates", data={"currency": "USD", "rate_to_eur": "0,5", "ref_date": "2026-12-31"}, follow_redirects=False)
    assert add.status_code == 303
    with Session(e) as db:
        doc = db.get(PurchaseDocument, doc_id)
        assert [line_eur(doc, l) for l in doc.lines] == [Decimal("82"), Decimal("246")]  # cambio fissato sul documento


def test_assign_split_and_cost_untouched(shop):
    c, e = shop
    doc_id = create(c, pasted=TABLE)
    cap, term = [l[0] for l in lines(e, doc_id)]
    cat, calypso, stock = (tag(e, n) for n in ("Componenti e materiali", "Calypso", "Magazzino"))
    assign(c, doc_id, {cap: {"pn": "ASM", "use": "MATERIALE", "category": cat, "destination": calypso},
                       term: {"pn": "EUR10", "split": "5", "pick": "on"}}, bulk_category=cat, bulk_destination=stock)
    rows = lines(e, doc_id)
    assert sum(l[2] for l in rows) == Decimal("77.25")
    assert [(l[1], l[2], l[3]) for l in rows] == [(10, Decimal("0.63"), "ASM"), (30, Decimal("65.67"), "EUR10"), (5, Decimal("10.95"), None)]
    with Session(e) as db:
        assert db.get(PartNumber, "EUR10").costo_standard == 10
        assert pn_purchases(db, "EUR10")[0]["unit_eur"] == Decimal("65.67") / 30
        assert pn_purchases(db, "ASM")[0]["unit_eur"] is None
    assert "Acquisti registrati" in c.get("/pn/EUR10").text
    report = c.get("/purchases/report?year=2026").text
    assert "65.67" in report and "Da assegnare" in report and "77.25" in report


def test_bad_assignment_saves_nothing(shop):
    c, e = shop
    with Session(e) as db:
        db.add(Abbreviation(kind="TIPO", name="Schema", abbr="SCH", is_document=True))
        doc = PartNumber(pn="DOC", cat_abbr="EL", tipo_abbr="SCH", progressivo=1, rev="1", val="", classificazione="MAKE", valuta="EUR")
        db.add(doc)
        db.commit()
    doc_id = create(c, pasted=TABLE)
    a, b = [l[0] for l in lines(e, doc_id)]
    for bad in ({"pn": "INESISTENTE"}, {"pn": "DOC"}, {"split": "35"}, {"category": str(tag(e, "Calypso"))}):
        assert "Nessuna modifica salvata" in assign(c, doc_id, {a: {"pn": "EUR10"}, b: bad}, 400).text
    assert [l[3] for l in lines(e, doc_id)] == [None, None] and len(lines(e, doc_id)) == 2


def test_credit_note_subtracts(shop):
    c, _ = shop
    create(c, line_description="Merce", declared_net="100")
    create(c, line_description="Reso", declared_net="30", kind="NOTA_CREDITO", number="NC-1")
    assert "70.00" in c.get("/purchases/report").text


def test_export_is_safe_for_excel(shop):
    c, _ = shop
    create(c, line_description="=1+1", declared_net="12,50")
    r = c.get("/purchases/export.csv?year=2026")
    assert r.text.startswith("\ufeff") and ";'=1+1;" in r.text and ";12,50;" in r.text


def test_used_tag_and_deletes(shop):
    c, e = shop
    doc_id = create(c, line_description="Canone", declared_net="12")
    (lid, *_), = lines(e, doc_id)
    cat = tag(e, "Software")
    assign(c, doc_id, {lid: {"category": cat}})
    assert "non si può eliminare" in c.post(f"/purchases/tags/{cat}/delete").text
    c.post("/purchases/tags", data={"kind": "DESTINAZIONE", "name": "Nuovo progetto"})
    assert "esiste già" in c.post("/purchases/tags", data={"kind": "DESTINAZIONE", "name": "nuovo PROGETTO"}).text
    c.post(f"/purchases/{doc_id}/delete")
    with Session(e) as db:
        assert db.query(PurchaseDocument).count() == 0 and db.query(PurchaseLine).count() == 0


def test_deadline_only_for_eu_goods():
    d = PurchaseDocument(vat_regime="UE_BENI", received_date=date(2026, 12, 30))
    assert td18_deadline(d) == date(2027, 1, 15)
    d.received_date = date(2027, 11, 2)
    assert td18_deadline(d) == date(2027, 12, 15)
    d.vat_regime = "EXTRA_UE_BENI"
    assert td18_deadline(d) is None


def test_login_required(ctx):
    c, _ = ctx
    for path in ("/purchases", "/purchases/new", "/purchases/1", "/purchases/report", "/purchases/export.csv", "/purchases/tags"):
        assert c.get(path, follow_redirects=False).headers["location"] == "/login"
    assert c.post("/purchases/1/delete", follow_redirects=False).headers["location"] == "/login"
