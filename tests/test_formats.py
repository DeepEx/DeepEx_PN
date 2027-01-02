"""Formati PDF dei fornitori minori. Dati inventati, stessa struttura dei documenti veri."""
from datetime import date
from decimal import Decimal as D

import pytest

from test_costs import ctx  # noqa: F401  (per primo: imposta ambiente e percorso di app/)

from invoice_pdf import parse_invoice
from test_inbox import files
from test_purchases import shop  # noqa: F401

MOUSER = """1 999-ABC
codice articolo produttore: ABC 12
Acme Resistori SMD / Resistori
TARIC:8533210000 ECCN:EAR99 COO:CN ACO:-- COD:--
4 4 0 3.250 13.00
3 999-DEF
codice articolo produttore: DEF
Acme Condensatori
/ Condensatori
US HTS:8532240020 ECCN:EAR99 COO:CN ACO:-- COD:--
10 5 5 0.101 0.51
Fattura N.
Invoice No.
90000001
Data Fattura
Invoice Date
14-MAY-26
Unit Price(EUR)
Spedizione intra-comunitaria , esente Iva.
13.51 0.00 2.00 0.00 0.00
Importo Prepagato Prepaid EUR 15.51
"""
APSO = """APSOparts GmbH
10.000 11 2003 1446
O-Ring nero
10 x 2
Peso della posizione 0.0297 kg
pz
10
100 pz
0.10 124.85 12.49 12.49 4
Codice SA CH: 4016
Riporto 12.49
20.000 11 2003 1447
Guarnizione
Peso della posizione 1.0 kg
pz
1'000
100 pz
10.00 123.53 1'235.30 1'235.27 4
Valore della merce 1'247.76
Somma: Porto, imballo, UPS Standard 15.00
*I4:  4 MwSt (D) EU 0 % su 1'262.76 0.00
Totale IVA incl. EUR 1'262.76
Operazione Intra CEE non imponibile ai sensi articolo 6a ff UstG.
Stuttgart, 12.05.2026Transazione con carta di credito - no. fattura. 900001
"""
AUTODESK = """Autodesk Ireland Operations UC
Invoice no.:
9000000001
Invoice date:
13.11.2026
1 55-000 Fusion
Contract Period:
01 Dec 2026 - 30 Nov 2027
1 1.595,00 -59,50 1.535,50
Subtotal 1.535,50
VAT (0%) 0,00
Total (EUR) 1.535,50
Reverse charge VAT
"""
BOTBLOX = """BotBlox, Inc. Fattura per l'ordine #9001
Credit Card (via Stripe) ($190.00)
19th Mar 2026
FedEx
Qtà Codice/SKU Nome prodotto Prezzo Totale
2 SW-1 Switch piccolo $65.00 $130.00
1 CB-2 Cavo lungo
due metri $10.00 $10.00
Subtotale $140.00
Spedizioni $50.00
Totale: $190.00
"""
ARDUCAM = """Nanjing Arducam Electronics Technology co., LTD
From Order #900000001
Order Date: 2026-03-01
No SKU Products Qty Unit Price Subtotal
1 B0001 Camera USB
8 MP
bassa luce
1 $119.99 $119.99
Subtotal: $119.99
Shipping Cost: $6
Grand Total: $125.99
"""
AMAZON = """Fattura
Pagina 1 di 1
Venduto da Negozio Prova GmbH
P. IVA DE000
Numero fattura DE9ABC
Data di fatturazione / Data di consegna 15 luglio 2026
Prezzo totale (IVA inclusa)
Notebook grigio
16 GB
512 GB
ASIN: B000000001
1 € 1.287,78 0% (1) € 1.287,78
Costi di spedizione € 5,00 € 5,00
Promozioni -€ 17,27 -€ 17,27
Totale fattura € 1.275,51
(1) Cessione Intracomunitaria di beni esenti - Articolo 138
"""

JLC = """JiaLiChuang (HongKong) Co., Limited
Unit 21, 28/F
+86 755 00000000
JLCPCB.COM
INVOICE

Invoice No: 1234567A20261230
Invoice Date: 02/01/2027
Ship To:
via Prova 12
Roma 00100
VAT No:
Billing To:
via Prova, 1
VAT No:IT01234567890
1
\t
2-layer Bare Rigid Printed circuit board
\t
GERBER_RF_Y56
\t
Y56
\t
5
\t
EUR €0.38
\t
EUR €1.88
2
\t
Rigid Populated printed circuit board
\t
GERBER_LB_Y55
\t
SMT026-Y55
\t
5

(1 set=1pcs, total 5pcs)
\t
EUR €264.23
\t
EUR €1,321.17
Merchandise Total: EUR €1,323.05
Shipping: EUR €42.76
Discount: -EUR €3.90
Subtotal: EUR €1,361.91
Import Taxes: EUR €150.38
Duty & Tax Disbursement Fee: EUR €1.98
Payment fee: EUR €11.57
Grand Total: EUR €1,525.84
"""


@pytest.mark.parametrize("text,head,lines", [
    (MOUSER, ("Mouser Electronics", "90000001", date(2026, 5, 14), "UE_BENI", "EUR", D("2.00"), D("15.51")),
     [("Acme Resistori SMD / Resistori", 4, D("13.00"), "999-ABC", "ABC 12"), ("Acme Condensatori / Condensatori", 5, D("0.51"), "999-DEF", "DEF")]),
    (APSO, ("APSOparts GmbH", "900001", date(2026, 5, 12), "UE_BENI", "EUR", D("15.00"), D("1262.76")),
     [("O-Ring nero 10 x 2", 10, D("12.49"), "11 2003 1446", None), ("Guarnizione", 1000, D("1235.27"), "11 2003 1447", None)]),
    (AUTODESK, ("Autodesk", "9000000001", date(2026, 11, 13), "ESTERO_SERVIZI", "EUR", 0, D("1535.50")),
     [("Fusion 01 Dec 2026 - 30 Nov 2027", 1, D("1535.50"), None, None)]),
    (BOTBLOX, ("BotBlox", "9001", date(2026, 3, 19), "EXTRA_UE_BENI", "USD", 50, 190),
     [("Switch piccolo", 2, 130, "SW-1", "SW-1"), ("Cavo lungo due metri", 1, 10, "CB-2", "CB-2")]),
    (ARDUCAM, ("Arducam", "900000001", date(2026, 3, 1), "EXTRA_UE_BENI", "USD", 6, D("125.99")),
     [("Camera USB 8 MP bassa luce", 1, D("119.99"), "B0001", "B0001")]),
    (AMAZON, ("Negozio Prova GmbH", "DE9ABC", date(2026, 7, 15), "UE_BENI", "EUR", 5, D("1275.51")),
     [("Notebook grigio 16 GB 512 GB", 1, D("1287.78"), "B000000001", None), ("Promozioni", 1, D("-17.27"), None, None)]),
    (JLC, ("JLCPCB", "1234567A20261230", date(2027, 1, 2), "EXTRA_UE_BENI", "EUR", D("52.41"), D("1525.84")),
     [("2-layer Bare Rigid Printed circuit board GERBER_RF_Y56", 5, D("1.88"), "Y56", None),
      ("Rigid Populated printed circuit board GERBER_LB_Y55", 5, D("1321.17"), "SMT026-Y55", None),
      ("Import Taxes: dazi e IVA all'importazione", 1, D("150.38"), None, None)]),
])
def test_formats(text, head, lines):
    i = parse_invoice(text)
    assert (i.supplier, i.number, i.doc_date, i.vat_regime, i.currency, i.extra_cost, i.total) == head
    assert [(l.description, l.qty, l.amount, l.supplier_code, l.mpn) for l in i.lines] == lines


def test_mouser_without_vat_wording_is_left_to_clarify():
    assert parse_invoice(MOUSER.replace("Spedizione intra-comunitaria , esente Iva.", "INCOTERMS: FCA")).vat_regime == "ALTRO"


@pytest.mark.parametrize("text,old,new", [
    (MOUSER, "0.51\n", "0.61\n"), (MOUSER, "2.00 0.00 0.00", "0.00 2.00 0.00"), (MOUSER, "EUR 15.51", "EUR 16.51"), (MOUSER, "3 999-DEF", "999-DEF"),
    (APSO, "1'235.27 4", "1'235.20 4"), (APSO, "non imponibile", "imponibile"), (APSO, "12.05.2026", "32.05.2026"),
    (AUTODESK, "Reverse charge", "Local"), (AUTODESK, "Total (EUR) 1", "Total (EUR) 2"),
    (BOTBLOX, "Totale: $190", "Totale: $191"), (BOTBLOX, "1 CB-2", "CB-2"), (BOTBLOX, "19th Mar", "19th Xyz"),
    (ARDUCAM, "Cost: $6", "Cost: $7"), (AMAZON, "5,00 € 5,00", "5,00 € 6,00"), (AMAZON, "fattura DE9ABC", "fattura DE9ABC\nNumero fattura DE9ABD"),
    (AMAZON, "Cessione", "Vendita"),
    (JLC, "€1.88", "€1.98"), (JLC, "-EUR €3.90", "EUR €3.90"), (JLC, "Grand Total: EUR €1,5", "Grand Total: EUR €1,4"), (JLC, "2\n\t\nRigid", "Rigid"),
])
def test_doubtful_documents_are_refused(text, old, new):
    assert old in text
    with pytest.raises(ValueError):
        parse_invoice(text.replace(old, new, 1))


def test_other_documents_are_unknown():
    assert parse_invoice("Mouser Arducam Amazon estratto conto") is None


def test_pasted_invoice(shop):
    c, e = shop
    old = JLC.replace("Import Taxes: EUR €150.38\nDuty & Tax Disbursement Fee: EUR €1.98\n", "").replace("1,525.84", "1,373.48")
    r = c.post("/purchases/paste", data={"text": JLC.replace("\n", "\r\n")}, follow_redirects=False)
    page = c.get(r.headers["location"]).text
    assert "SMT026-Y55" in page or "GERBER_LB_Y55" in page
    assert "la riga va corretta" in page
    for text, message in (("ciao", "Non riconosco"), (old, "Collegato"), (JLC.replace("€1.88", "€9.88"), "somma delle righe")):
        answer = c.post("/purchases/paste", data={"text": text}).text
        assert message in answer or message == "Collegato"
    assert [f[1] for f in files(e)] == ["DA_CONTROLLARE", "REGISTRATO"]
    r = c.post("/purchases/paste", data={"text": AMAZON.replace("\n", "  \r\n")}, follow_redirects=False)
    assert "Notebook grigio 16 GB 512 GB" in c.get(r.headers["location"]).text
