"""Fatture in dollari: formati dei fornitori e cambio BCE. Dati inventati, stessa struttura dei documenti veri."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from test_costs import add_rate, ctx, login  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

import ecb
from invoice_pdf import parse_invoice
from models import PurchaseDocument, PurchaseFile
from purchase_inbox import NO_RATE, UNKNOWN, retry_waiting, same_supplier
from purchases import doc_eur
from test_inbox import check, fake_pdf, files, mail, pdf  # noqa: F401
from test_purchases import create, shop  # noqa: F401

BLUE = """Blue Robotics
INVOICE
Order Number: 900001
Order Date: August 11, 2026
Product HS Code Country/Origin Quantity Unit Price Total
Level Converter
Revision: BR-1
SKU: BR-1
8534.00.00 USA 2 $30.00 $60.00
Product HS Code Country/Origin Quantity Unit Price Total
Depth Sensor - 0–30
bar (~300 m)
Revision: BR-2
SKU: BR-2
9026.20.4000 United States 1 $1,090.00 $1,090.00
Subtotal $1,150.00
Taxes $0.00
Shipping $33.44
Total $1,183.44
All prices are US Dollars
Account Name: Blue Robotics Inc.
Please direct any questions or concerns to sales@bluerobotics.com.
"""
PURE = """INVOICE
No.: UL1-TEST//26-1 Date:  Aug.3rd,2026
No. Parts No. DESCRIPTION QUANTITY  (pcs) UNIT PRICE  (USD) TOTAL AMOUNT ( USD)
1 CONN8M//1M CAT6//CONN8M
CAT6
2 US$186.00 US$372.00
2 CAP 8 PIN 3 US$10.00 US$30.00
Shipping Cost Fedex US$78.00
Total 5 US$480.00
Ship to:
Beneficiary: Pure Pro Technology Co.,Ltd.
"""
CSV = "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE\n" + "".join(
    f"EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,{d},{v}\n" for d, v in (("2026-08-10", "1.6"), ("2026-08-11", "1.25")))


def test_blue_robotics():
    inv = parse_invoice(BLUE)
    assert (inv.number, inv.doc_date, inv.currency, inv.vat_regime, inv.extra_cost, inv.total) == \
        ("900001", date(2026, 8, 11), "USD", "EXTRA_UE_BENI", Decimal("33.44"), Decimal("1183.44"))
    assert [(l.mpn, l.description, l.qty, l.amount) for l in inv.lines] == [
        ("BR-1", "Level Converter", 2, 60), ("BR-2", "Depth Sensor - 0–30 bar (~300 m)", 1, 1090)]


def test_pure_pro():
    inv = parse_invoice(PURE)
    assert (inv.number, inv.doc_date, inv.currency, inv.extra_cost, inv.total) == ("UL1-TEST//26-1", date(2026, 8, 3), "USD", 78, 480)
    assert [(l.description, l.qty, l.amount) for l in inv.lines] == [("CONN8M//1M CAT6//CONN8M CAT6", 2, 372), ("CAP 8 PIN", 3, 30)]


@pytest.mark.parametrize("text,old,new", [
    (BLUE, "$60.00", "$61.00"), (BLUE, "Taxes $0.00", "Taxes $9.00"), (BLUE, "Total $1,183.44", "Total $1,083.44"), (BLUE, "SKU: BR-2", "x"),
    (BLUE, "US Dollars", "Euro"), (BLUE, "August", "Agosto"), (BLUE, "Subtotal $1", "Discount -$5.00\nSubtotal $1"),
    (PURE, "US$372.00", "US$370.00"), (PURE, "Total 5", "Total 6"), (PURE, "2 CAP", "3 CAP"), (PURE, "US$480", "US$489"),
    (PURE, "Shipping Cost", "Bank fee US$5.00\nShipping Cost"), (PURE, "Aug.3rd", "Aug.33rd"),
])
def test_doubtful_invoices_are_refused(text, old, new):
    assert old in text
    with pytest.raises(ValueError):
        parse_invoice(text.replace(old, new, 1))


def test_ecb_rate(monkeypatch):
    asked = []
    monkeypatch.setattr(ecb, "fetch", lambda url: asked.append(url) or CSV)
    assert ecb.rate_to_eur("USD", date(2026, 8, 12)) == (Decimal("0.8"), date(2026, 8, 11))
    assert ecb.rate_to_eur("USD", date(2026, 8, 10)) == (Decimal("0.625"), date(2026, 8, 10))
    assert "D.USD.EUR" in asked[0] and "startPeriod=2026-08-02&endPeriod=2026-08-12" in asked[0]
    for broken in ("", "<html>", "TIME_PERIOD,OBS_VALUE\n2026-08-11,0\n", "TIME_PERIOD,OBS_VALUE\nieri,1\n"):
        monkeypatch.setattr(ecb, "fetch", lambda url: broken)
        assert ecb.rate_to_eur("USD", date(2026, 8, 12)) is None
    assert ecb.rate_to_eur("EUR", date(2026, 8, 12)) is None


def test_dollar_invoice_waits_for_the_rate_then_registers(shop, fake_pdf, monkeypatch):
    c, e = shop
    check(e, {1: mail(("br.pdf", pdf(BLUE)))})
    assert files(e) == [("br.pdf", "DA_REGISTRARE", None)] and NO_RATE in c.get("/purchases").text
    monkeypatch.setattr(ecb, "fetch", lambda url: CSV)
    with Session(e) as db:
        assert retry_waiting(db, NO_RATE) == 1
        doc, = db.query(PurchaseDocument).all()
        assert (doc.currency, doc.rate_to_eur, doc.created_by) == ("USD", Decimal("0.8"), "posta")
        assert doc_eur(doc) == Decimal("946.752") and "Cambio BCE del 2026-08-11" in doc.note
        assert retry_waiting(db, NO_RATE) == 0
        page = c.get(f"/purchases/{doc.id}").text
    assert "bolletta doganale" in page and "946,75" in page


def test_saved_rate_is_the_fallback(shop, fake_pdf):
    c, e = shop
    add_rate(e)
    check(e, {1: mail(("pp.pdf", pdf(PURE)))})
    with Session(e) as db:
        doc, = db.query(PurchaseDocument).all()
        assert doc.rate_to_eur == Decimal("0.8") and "pagina Cambi" in doc.note


def test_files_left_by_an_older_version_are_read_again(shop, fake_pdf, monkeypatch):
    _, e = shop
    monkeypatch.setattr(ecb, "fetch", lambda url: CSV)
    with Session(e) as db:
        for n, text in enumerate((BLUE, "Altro fornitore")):
            db.add(PurchaseFile(sha256=str(n), filename=f"{n}.pdf", content=pdf(text), source="POSTA", received_date=date(2027, 1, 2),
                                status="DA_REGISTRARE", message=f"{UNKNOWN}: da registrare a mano."))
        db.add(PurchaseFile(sha256="x", filename="mail", source="POSTA", received_date=date(2027, 1, 2), status="SCARTATO", message=UNKNOWN))
        db.commit()
        assert retry_waiting(db, UNKNOWN, NO_RATE) == 1
    assert [f[1] for f in files(e)] == ["DA_CONTROLLARE", "DA_REGISTRARE", "SCARTATO"]


def test_manual_form_uses_ecb_when_rate_is_empty(shop, monkeypatch):
    c, e = shop
    monkeypatch.setattr(ecb, "fetch", lambda url: CSV)
    doc_id = create(c, line_description="Canone", declared_net="10", currency="USD", doc_date="2026-08-11")
    with Session(e) as db:
        assert db.get(PurchaseDocument, doc_id).rate_to_eur == Decimal("0.8")


def test_supplier_names():
    assert same_supplier("Blue Robotics Inc.", "Blue Robotics") and same_supplier("Pure Pro", "Pure Pro Technology")
    assert not same_supplier("Blue", "Blue Robotics") and not same_supplier("Blue Ocean", "Blue Robotics")
