"""Pagina iniziale e menu. Dati inventati."""
import pytest
from sqlalchemy.orm import Session

from test_costs import ctx, login  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

from models import PartNumber, PurchaseDocument
from numbers_it import fmt_euro
from test_purchases import create, shop  # noqa: F401


def test_empty_dashboard(shop):
    page = shop[0].get("/").text
    assert "articoli senza costo" in page  # i P/N di prova
    with Session(shop[1]) as db:
        db.query(PartNumber).update({"costo_standard": 1})
        db.commit()
    page = shop[0].get("/").text
    assert "Niente in sospeso" in page and "Nessuna spesa" in page and "0,00 €" in page


def test_dashboard_shows_work_and_spending(shop):
    c, e = shop
    create(c, counterparty="Officina <b>", number="1", doc_date="2026-03-20", received_date="2026-03-20", line_description="x", declared_net="1234.5")
    create(c, counterparty="Altra", number="2", doc_date="2026-03-02", received_date="", line_description="x", declared_net="100", vat_regime="ITALIA")
    create(c, counterparty="Altra", number="3", doc_date="2025-02-02", received_date="", line_description="x", declared_net="7", vat_regime="ITALIA")
    create(c, counterparty="Altra", number="4", doc_date="2026-04-02", received_date="", line_description="x", declared_net="34.5", vat_regime="ITALIA", kind="NOTA_CREDITO")
    page = c.get("/").text
    assert "1.300,00 €" in page and "mar 2026: ricavi 0,00 €, spese 1.334,50 €" in page and "spese -34,50 €" in page
    assert "Officina &lt;b&gt;" in page and "Da assegnare" in page
    assert "1 oltre la scadenza" in page and "todo=td18" in page
    assert "7,00 €" in c.get("/?year=2025").text and "1.300,00 €" in c.get("/?year=boh").text
    listed = c.get("/purchases?todo=td18").text
    assert "Officina" in listed and ">Altra<" not in listed
    with Session(e) as db:
        db.query(PurchaseDocument).update({"sent_on": PurchaseDocument.doc_date})
        db.commit()
    assert "TD18 da verificare" not in c.get("/").text


@pytest.mark.parametrize("path,area,label", [
    ("/", None, "Dashboard"), ("/pn", "Catalogo", "Part number"), ("/pn/new", "Catalogo", "Nuovo P/N"), ("/admin/checks", "Catalogo", "Controlli"),
    ("/purchases", "Gestionale", "Spese"), ("/sales", "Gestionale", "Ricavi"), ("/purchases/report", "Gestionale", "Riepilogo"), ("/suppliers", "Gestionale", "Fornitori"), ("/admin/rates", "Gestionale", "Cambi"),
])
def test_menu_marks_area_and_page(shop, path, area, label):
    page = shop[0].get(path).text
    assert page.count("<!doctype") == 1 and page.count("</html>") == 1
    assert f"<title>DeepEx – {label}</title>" in page and page.count('aria-current="page"') == 1
    assert ("Cambi</a>" in page) == (area == "Gestionale") and ("Controlli</a>" in page) == (area == "Catalogo")


def test_login_page_has_no_menu(ctx):
    page = ctx[0].get("/login").text
    assert "Catalogo" not in page and "username" in page


def test_dashboard_needs_login(ctx):
    assert ctx[0].get("/", follow_redirects=False).status_code == 303


def test_euro_format():
    assert [fmt_euro(v) for v in ("1234567.891", "-0.5", None)] == ["1.234.567,89", "-0,50", ""] and fmt_euro("1234.6", 0) == "1.235"
