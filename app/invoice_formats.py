"""Altri formati di fattura in PDF. Ognuno si accetta solo se righe, spese e totale tornano."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from invoice_pdf import MONTHS, ParsedInvoice
from purchase_import import CENT, LIMITS, ParsedLine

MONTHS_IT = {m: i for i, m in enumerate(
    "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split(), start=1)}
POINT = r"-?\d[\d,']*(?:\.\d+)?"  # 1,234.56 oppure 1'234.56
COMMA = r"-?\d[\d.]*(?:,\d+)?"  # 1.234,56


def _point(raw: str) -> Decimal:
    return Decimal(re.sub("[,']", "", raw))


def _comma(raw: str) -> Decimal:
    return Decimal(raw.replace(".", "").replace(",", "."))


def _find(name: str, what: str, pattern: str, text: str) -> re.Match:
    found = re.search(pattern, text, re.M)
    if not found:
        raise ValueError(f"{name}: {what} non trovato.")
    return found


def _day(name: str, year, month, day) -> date:
    try:
        return date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        raise ValueError(f"{name}: data della fattura non valida.")


def _line(name: str, qty: str | Decimal, amount: Decimal, description: str, code: str | None = None, **more) -> ParsedLine:
    text, qty = " ".join(description.split()), Decimal(qty)
    if not text or qty <= 0:
        raise ValueError(f"{name}: una riga non è leggibile.")
    cut = {k: " ".join(v.split())[:LIMITS[k]] for k, v in more.items() if v}
    return ParsedLine(description=text[:LIMITS["description"]], qty=qty, amount=amount.quantize(CENT),
                      supplier_code=code and " ".join(code.split())[:LIMITS["supplier_code"]], **cut)


def _done(name: str, number: str, day: date, regime: str, lines: list[ParsedLine], goods: Decimal, extra: Decimal, total: Decimal,
          currency: str = "EUR", note: str | None = None) -> ParsedInvoice:
    if not lines or sum((l.amount for l in lines), Decimal(0)) != goods or goods + extra != total:
        raise ValueError(f"{name}: righe, spese, IVA o totale non tornano.")
    return ParsedInvoice(name, number, day, regime, lines, extra, total, currency, note=note)


def mouser(text: str) -> ParsedInvoice:
    name = "Mouser Electronics"
    number = _find(name, "numero", r"^Invoice No\.\s+(\d+) *$", text)
    when = _find(name, "data", r"^Invoice Date\s+(\d{1,2})-([A-Z]{3})-(\d{2}) *$", text)
    prepaid = _find(name, "totale", rf"Prepaid EUR +({POINT})", text)
    sums = _find(name, "riepilogo", rf"^({POINT}) ({POINT}) ({POINT}) ({POINT}) ({POINT}) *$(?=\s+Importo Prepagato)", text)
    goods, packing, shipping, vat, tariff = (_point(v) for v in sums.groups())
    if vat:
        raise ValueError(f"{name}: la fattura ha l'IVA, registrala a mano.")
    lines = []
    for m in re.finditer(rf"^\d+ (\S.*)\ncodice articolo produttore: *(.+)\n((?:.+\n){{1,4}}?)(?:TARIC|US HTS):.*\n\d+ (\d+) \d+ {POINT} ({POINT}) *$", text, re.M):
        if _point(m[5]):
            lines.append(_line(name, m[4], _point(m[5]), m[3], m[1], mpn=m[2]))
    inside = re.search(r"intra-?comunitaria", text, re.I)
    return _done(name, number[1], _day(name, 2000 + int(when[3]), MONTHS.get(when[2].title()), when[1]), "UE_BENI" if inside else "ALTRO",
                 lines, goods, packing + shipping + tariff, _point(prepaid[1]),
                 note=None if inside else "Regime IVA non scritto sulla fattura: forse è un acquisto da fuori UE, da chiarire.")


def apsoparts(text: str) -> ParsedInvoice:
    name = "APSOparts GmbH"
    head = _find(name, "numero", r"(\d{2})\.(\d{2})\.(\d{4}).*no\. fattura\.? *(\d+)", text)
    goods = _find(name, "valore della merce", rf"^Valore della merce +({POINT}) *$", text)
    ship = re.search(rf"^Somma: Porto, imballo.*? ({POINT}) *$", text, re.M)
    total = _find(name, "totale", rf"^Totale IVA incl\. EUR +({POINT}) *$", text)
    if "Intra CEE non imponibile" not in text:
        raise ValueError(f"{name}: non è una vendita UE senza IVA.")
    lines = []
    for m in re.finditer(rf"^\d+\.\d{{3}} (\d[\d ]*)\n((?:(?!\d+\.\d{{3}} \d).*\n)+?)pz\n({POINT})\n{POINT} pz\n{POINT} {POINT} {POINT} ({POINT}) \d+ *$", text, re.M):
        described = re.sub(r"^(?:Peso della posizione|Riporto).*$", "", m[2], flags=re.M)
        lines.append(_line(name, _point(m[3]), _point(m[4]), described, m[1]))
    return _done(name, head[4], _day(name, head[3], head[2], head[1]), "UE_BENI", lines, _point(goods[1]),
                 _point(ship[1]) if ship else Decimal(0), _point(total[1]))


def autodesk(text: str) -> ParsedInvoice:
    name = "Autodesk"
    number = _find(name, "numero", r"^Invoice no\.:\s*(\d+) *$", text)
    when = _find(name, "data", r"^Invoice date:\s*(\d{2})\.(\d{2})\.(\d{4}) *$", text)
    sub = _find(name, "imponibile", rf"^Subtotal(?: \(EUR\))?\s+({COMMA}) *$", text)
    total = _find(name, "totale", rf"^Total \(EUR\)\s+({COMMA}) *$", text)
    if "Reverse charge" not in text:
        raise ValueError(f"{name}: non è un servizio UE senza IVA.")
    lines = [_line(name, m[3], _comma(m[4]), f"{m[1]} {m[2]}") for m in re.finditer(
        rf"^\d+ \S+ (.+)\nContract Period:\s*(.+)\n(\d+) {COMMA} {COMMA} ({COMMA}) *$", text, re.M)]
    return _done(name, number[1], _day(name, when[3], when[2], when[1]), "ESTERO_SERVIZI", lines, _comma(sub[1]), Decimal(0), _comma(total[1]))


def botblox(text: str) -> ParsedInvoice:
    name = "BotBlox"
    number = _find(name, "numero", r"Fattura per l'ordine #(\d+)", text)
    when = _find(name, "data", r"^(\d{1,2})(?:st|nd|rd|th) ([A-Z][a-z]{2})[a-z]* (\d{4})\b", text)
    sub, total = (_find(name, "totale", rf"^{k}:? +\$({POINT}) *$", text) for k in ("Subtotale", "Totale"))
    ship = re.search(rf"^Spedizion[ei]\b.*?\$({POINT}) *$", text, re.M)
    lines = [_line(name, m[1], _point(m[4]), m[3], m[2], mpn=m[2]) for m in re.finditer(
        rf"^(\d+) (\S+) ((?:.+\n){{0,3}}?.+?) \${POINT} \$({POINT}) *$", text[:sub.start()], re.M)]
    return _done(name, number[1], _day(name, when[3], MONTHS.get(when[2]), when[1]), "EXTRA_UE_BENI", lines, _point(sub[1]),
                 _point(ship[1]) if ship else Decimal(0), _point(total[1]), "USD", "È la conferma dell'ordine: il numero è quello dell'ordine.")


def arducam(text: str) -> ParsedInvoice:
    name = "Arducam"
    number = _find(name, "numero", r"From Order #(\d+)", text)
    when = _find(name, "data", r"Order Date: *(\d{4})-(\d{2})-(\d{2})", text)
    sub, ship, total = (_find(name, "totale", rf"^{k}: *\$({POINT}) *$", text) for k in ("Subtotal", "Shipping Cost", "Grand Total"))
    lines = [_line(name, m[3], _point(m[4]), m[2], m[1], mpn=m[1], manufacturer=name) for m in re.finditer(
        rf"^\d+ (\S+) ((?:.+\n){{1,6}}?)(\d+) \${POINT} \$({POINT}) *$", text[:sub.start()], re.M)]
    return _done(name, number[1], _day(name, *when.groups()), "EXTRA_UE_BENI", lines, _point(sub[1]), _point(ship[1]), _point(total[1]), "USD",
                 "Il numero è quello dell'ordine.")


def amazon(text: str) -> ParsedInvoice:
    name = "Amazon"
    numbers = set(re.findall(r"Numero fattura +(\S+)", text))
    if len(numbers) != 1:
        raise ValueError(f"{name}: il file contiene {len(numbers)} fatture, incolla in Spese il testo di una per volta.")
    seller = _find(name, "venditore", r"^Venduto da +(.+?) *$", text)[1]
    when = _find(name, "data", r"Data di fatturazione.*?(\d{1,2}) ([a-z]+) (\d{4})", text)
    total = _find(name, "totale", rf"^Totale fattura +€ ?({COMMA}) *$", text)
    if "Cessione Intracomunitaria" not in text:
        raise ValueError(f"{name}: non è una vendita UE senza IVA.")
    lines = [_line(name, m[3], _comma(m[4]), m[1], m[2]) for m in re.finditer(
        rf"^((?:(?!.*\(IVA inclusa\)|\d+ € ).+\n){{1,8}})ASIN: *(\S+)\n(\d+) € ?{COMMA} 0% .*?€ ?({COMMA}) *$", text, re.M)]
    for m in re.finditer(rf"^Promozioni +-€ ?{COMMA} +-€ ?({COMMA}) *$", text, re.M):
        lines.append(_line(name, "1", -_comma(m[1]), "Promozioni"))
    ship = sum((_comma(v) for v in re.findall(rf"^Costi di spedizione +€ ?{COMMA} +€ ?({COMMA}) *$", text, re.M)), Decimal(0))
    goods = sum((l.amount for l in lines), Decimal(0))
    return _done(seller, numbers.pop(), _day(name, when[3], MONTHS_IT.get(when[2]), when[1]), "UE_BENI", lines, goods, ship, _comma(total[1]),
                 note="Comprata su Amazon.")


def jlcpcb(text: str) -> ParsedInvoice:
    """Testo del PDF o copiato dalla pagina web: cambiano gli a capo, quindi si legge come una riga sola."""
    name = "JLCPCB"
    flat = " ".join(text.split())
    number = _find(name, "numero", r"Invoice No\.?:? *(\w+)", flat)
    when = _find(name, "data", r"Invoice Date: *(\d{2})/(\d{2})/(\d{4})", flat)
    money = rf"(EUR|USD) ?[€$]? ?({POINT})"
    sums = {k: (m[1], m[2], _point(m[3])) for k in ("Merchandise Total", "Shipping", "Discount", "Subtotal", "Import Taxes", "Duty & Tax Disbursement Fee",
                                                    "Payment fee", "Grand Total") if (m := re.search(rf"\b{k}: *(-?) *{money}", flat))}
    if not {"Merchandise Total", "Subtotal", "Grand Total"} <= set(sums) or len({v[1] for v in sums.values()}) != 1:
        raise ValueError(f"{name}: totali non trovati.")
    value = {k: -v[2] if v[0] else v[2] for k, v in sums.items()}
    fees = [value.get(k, Decimal(0)) for k in ("Shipping", "Discount", "Duty & Tax Disbursement Fee", "Payment fee")]
    taxes, goods, total = value.get("Import Taxes", Decimal(0)), value["Merchandise Total"], value["Grand Total"]
    if goods + fees[0] + fees[1] != value["Subtotal"]:
        raise ValueError(f"{name}: il totale parziale non torna.")
    body = flat[:flat.index("Merchandise Total")]
    rows = list(re.finditer(rf"(?<!\S)(\d+) (\S(?:(?!EUR |USD ).)*?) (\S+) (\d+)(?: ?\([^)]*\))? {money} {money}(?!\S)", _after_address(body)))
    lines = []
    for n, m in enumerate(rows, start=1):
        if int(m[1]) != n:
            raise ValueError(f"{name}: manca la riga {n}.")
        lines.append(_line(name, m[4], _point(m[8]), m[2], m[3]))
    note = None
    if lines and sum(l.amount for l in lines) != goods:
        raise ValueError(f"{name}: la somma delle righe non coincide con il totale.")
    if taxes:
        lines.append(_line(name, "1", taxes, "Import Taxes: dazi e IVA all'importazione"))
        note = (f"Tasse d'importazione {taxes} {sums['Grand Total'][1]} pagate a JLCPCB, contate come costo: "
                "se la bolletta doganale è intestata all'azienda, la parte di IVA si detrae e la riga va corretta.")
    return _done(name, number[1], _day(name, when[3], when[2], when[1]), "EXTRA_UE_BENI", lines, goods + taxes, sum(fees), total,
                 sums["Grand Total"][1], note)


def _after_address(body: str) -> str:
    """Le righe vengono dopo gli indirizzi, che finiscono con la partita IVA, e dopo l'eventuale intestazione."""
    if (last := body.rfind("VAT No:")) >= 0:
        body = re.sub(r"^VAT No: ?(?:[A-Z]{2}\w+)?", "", body[last:])
    return re.split(r"Ext\. ?Price", body)[-1]


READERS = (  # testo che deve comparire, lettore
    (("codice articolo produttore", "Invoice No."), mouser),
    (("APSOparts", "no. fattura"), apsoparts),
    (("Autodesk Ireland", "Invoice no."), autodesk),
    (("BotBlox", "Fattura per l'ordine #"), botblox),
    (("Arducam", "From Order #"), arducam),
    (("JiaLiChuang", "Merchandise Total", "Grand Total"), jlcpcb),
    (("Venduto da", "Numero fattura", "ASIN:"), amazon),
)


def read(text: str) -> ParsedInvoice | None:
    return next((reader(text) for marks, reader in READERS if all(m in text for m in marks)), None)
