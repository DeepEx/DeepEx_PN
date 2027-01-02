"""Ricavi: fatture emesse, incassi, margine. Dati inventati."""
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from test_costs import ctx, login  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

from invoice_xml import Issued, parse_fattura
from models import PurchaseFile, SalesInvoice
from purchase_inbox import retry_waiting
from test_folder_xml import ISSUED, OWN, SELLER, own_vat, row, xml  # noqa: F401
from test_inbox import files  # noqa: F401
from test_purchases import create, shop, tag  # noqa: F401

PAY = "<DatiPagamento>{}</DatiPagamento></FatturaElettronicaBody>"


def issued(rows, summary, pay="", **kw):
    data = xml(rows, summary, seller=OWN, buyer=SELLER, **kw)
    return data.replace(b"</FatturaElettronicaBody>", PAY.format(pay).encode()) if pay else data


def due(day, amount):
    return f"<DettaglioPagamento><DataScadenzaPagamento>{day}</DataScadenzaPagamento><ImportoPagamento>{amount}</ImportoPagamento></DettaglioPagamento>"


def read(data):
    with pytest.raises(Issued) as e:
        parse_fattura(data)
    return e.value.invoice


def upload(c, *data):
    return c.post("/purchases/files", files=[("files", (f"{n}.xml", d)) for n, d in enumerate(data)], follow_redirects=False)


def stored(engine):
    with Session(engine) as db:
        return [(s.number, s.customer, s.payable, s.collected, s.due_date, s.lines[0].project_id, s.note) for s in db.query(SalesInvoice).order_by(SalesInvoice.id)]


def test_issued_invoice_is_read():
    inv = read(issued([row("Consulenza", "200.00"), row("Nota", "0.00")], [("200.00", "44.00")], due("2026-05-31", "144") + due("2026-04-30", "100")))
    assert (inv.customer, inv.payable, inv.vat_amount, inv.due_date, len(inv.lines)) == ("Noi", 244, 44, date(2026, 4, 30), 1)
    assert "2026-04-30 100.00, 2026-05-31 144.00" in inv.note
    split = issued([row("A", "100.00")], [("100.00", "22.00")]).replace(b"</Imposta>", b"</Imposta><EsigibilitaIVA>S</EsigibilitaIVA>")
    assert read(split).payable == 100
    held = issued([row("A", "100.00")], [("100.00", "22.00")], extra="<DatiRitenuta><ImportoRitenuta>20.00</ImportoRitenuta></DatiRitenuta>")
    assert read(held).payable == 102
    with pytest.raises(ValueError, match="Fattura emessa"):
        parse_fattura(issued([row("A", "100.00")], [("150.00", "22.00")]))


def test_same_number_is_registered_once(shop):
    c, e = shop
    assert upload(c, ISSUED, ISSUED + b"\n").headers["location"].startswith("/sales")
    assert len(stored(e)) == 1 and [f[1] for f in files(e)] == ["REGISTRATO"] * 2
    upload(c, ISSUED.replace(b"200.00", b"300.00"))
    assert len(stored(e)) == 1 and "totale diverso: 344.00" in stored(e)[0][6]
    assert "In arrivo" not in c.get("/purchases").text and "1/001" not in c.get("/purchases").text


def test_invoices_ignored_before_come_in(shop):
    c, e = shop
    with Session(e) as db:
        db.add(PurchaseFile(sha256="x", filename="v.xml", content=ISSUED, source="POSTA", received_date=date(2027, 1, 2), status="SCARTATO",
                            message="Fattura emessa da noi, non una spesa."))
        db.commit()
        retry_waiting(db)
        retry_waiting(db)
    assert len(stored(e)) == 1
    c.post("/sales/1/delete")
    with Session(e) as db:
        retry_waiting(db)
    assert stored(e) == [] and files(e)[0][1] == "SCARTATO"  # eliminata a mano: non rientra


def test_collect_assign_and_margin(shop):
    c, e = shop
    upload(c, issued([row("Consulenza", "200.00")], [("200.00", "44.00")], due("2026-04-30", "244"), number="1/001"))
    rnd = tag(e, "R&D")
    save = lambda **v: c.post("/sales/1", data={"project_1": rnd, "due_date": "2026-04-30", "collected": "", "collected_on": "", "note": "", **v}, follow_redirects=False).status_code
    assert "scaduta 2026-04-30" in c.get("/sales").text and "1 oltre la scadenza" in c.get("/").text
    assert save(collected="100") == 400 and save(collected="300", collected_on="2026-05-01") == 400
    assert save(collected="100", collected_on="2026-05-01") == 303
    assert "144,00" in c.get("/sales?todo=collect").text
    upload(c, issued([row("Altro", "50.00")], [("50.00", "11.00")], number="2/001"), issued([row("Reso", "20.00")], [("20.00", "4.40")], number="3/001", kind="TD04"))
    assert [s[5] for s in stored(e)] == [rnd] * 3  # stesso cliente, stesso progetto
    create(c, line_description="x", declared_net="30", doc_date="2026-03-02", vat_regime="ITALIA", received_date="")
    page = c.get("/?year=2026").text
    assert "230,00 €" in page and "200,00 €" in page and "ricavi 230,00 €, spese 30,00 €" in page
    report = c.get("/purchases/report?year=2026").text
    assert "<td>R&amp;D</td><td class=\"num\">230,00</td><td class=\"num\">0,00</td>" in report and "-30,00" in report
    assert c.post("/sales/collected", data={"pick": ["1", "2", "3"], "collected_on": "2026-06-01"}).status_code == 200
    assert all(s[2] == s[3] for s in stored(e)) and "fatture emesse da incassare" not in c.get("/").text
    assert "è usata da 3 righe" in c.post(f"/purchases/tags/{rnd}/delete").text


def test_manual_income(shop):
    c, e = shop
    data = {"kind": "ALTRO", "customer": "Ente <b>", "doc_date": "2026-02-01", "description": "Contributo", "net": "1.000,50", "vat_amount": ""}
    add = lambda **v: c.post("/sales/new", data={**data, **v}, follow_redirects=False).status_code
    assert add(net="") == 400 and add(kind="FATTURA") == 400 and add(doc_date="ieri") == 400
    assert add() == 303 and stored(e)[0][2] == D("1000.50")
    assert "Ente &lt;b&gt;" in c.get("/sales").text and "1.000,50" in c.get("/sales/1").text
    assert add(kind="FATTURA", number="5") == 303 and add(kind="FATTURA", number="5") == 400


def test_sales_need_login(ctx):
    for path in ("/sales", "/sales/new", "/sales/1"):
        assert ctx[0].get(path, follow_redirects=False).headers["location"] == "/login"
