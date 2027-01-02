"""Costi: precisione, valute, costo zero, cambi, migrazione. Solo dati sintetici."""
import os, pathlib, sys
from datetime import date
from decimal import Decimal

os.environ.update(POSTGRES_USER='test', POSTGRES_PASSWORD='synthetic', POSTGRES_DB='synthetic', POSTGRES_HOST='localhost')
os.environ.setdefault("SECRET_KEY", "synthetic-session-only")
APP = pathlib.Path(__file__).resolve().parents[1] / 'app'
sys.path.insert(0, str(APP))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from auth import hash_password
from bom import compute_physical_rollup, compute_unit_cost
from db import Base, ensure_schema, get_db
from models import Abbreviation, BOMItem, ExchangeRate, PartNumber, User
from numbers_it import parse_number

POSTGRES = os.environ.get("PN_TEST_POSTGRES") == "1"
CSV_HEAD = "Categoria;Tipo;Versione;Descrizione;Codice;Prezzo (€)\n"


def make_engine():
    if POSTGRES:
        engine = create_engine("postgresql+psycopg://synthetic:synthetic-test-only@pn-api-test-db:5432/pn_api_test")
        Base.metadata.drop_all(engine)
        return engine
    return create_engine('sqlite+pysqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})


def part(pn, cost=None, currency="EUR", kind="BUY"):
    return PartNumber(pn=pn, cat_abbr="EL", tipo_abbr="CBR", progressivo=1, rev="1", val="",
                      descrizione=pn, classificazione=kind, costo_standard=cost, valuta=currency)


@pytest.fixture()
def ctx(monkeypatch):
    monkeypatch.chdir(APP)
    monkeypatch.setenv("DEEPEX_PN_API_TOKEN", "test-read")
    monkeypatch.setenv("DEEPEX_PN_WRITE_TOKEN", "test-write")
    from main import app
    engine = make_engine()
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(User(username="tester", password_hash=hash_password("synthetic")))
        db.add_all([part("RES", Decimal("0.003")), part("EUR10", Decimal("10")), part("USD10", Decimal("10"), "USD"),
                    part("ZERO", Decimal("0")), part("NONE"), part("SUB", kind="MAKE"), part("ASM", kind="MAKE")])
        db.commit()

    def dep():
        with Session(engine) as db:
            yield db
    app.dependency_overrides[get_db] = dep
    yield TestClient(app), engine
    app.dependency_overrides.clear()
    engine.dispose()


def bom(engine, *rows):
    with Session(engine) as db:
        db.add_all([BOMItem(parent_pn=p, child_pn=c, qty=Decimal(str(q))) for p, c, q in rows])
        db.commit()


def add_rate(engine, value="0.8"):
    with Session(engine) as db:
        db.add(ExchangeRate(currency="USD", rate_to_eur=Decimal(value), ref_date=date(2026, 12, 31), updated_by="t"))
        db.commit()


def cost(engine, pn="ASM"):
    with Session(engine) as db:
        return compute_unit_cost(db, pn, {}, [])


def api_cost(client, pn="ASM"):
    return client.get(f"/api/v1/parts/{pn}/cost", headers={"Authorization": "Bearer test-read"}).json()


def login(client):
    r = client.post("/login", data={"username": "tester", "password": "synthetic"}, follow_redirects=False)
    assert r.status_code == 303


def test_sub_cent_cost_is_kept(ctx):
    _, e = ctx
    bom(e, ("ASM", "RES", 100))
    with Session(e) as db:
        assert db.get(PartNumber, "RES").costo_standard == Decimal("0.003")
    res = cost(e)
    assert res.cost == Decimal("0.3") and not res.incomplete


def test_currencies_are_converted(ctx):
    c, e = ctx
    add_rate(e)
    bom(e, ("ASM", "EUR10", 1), ("ASM", "USD10", 1))
    assert cost(e).cost == Decimal("18")
    data = api_cost(c)
    assert (Decimal(data["unit_cost"]), data["valuta"], data["incomplete"]) == (Decimal("18"), "EUR", False)


def test_missing_rate_is_reported_through_subassembly(ctx):
    c, e = ctx
    bom(e, ("SUB", "USD10", 2), ("ASM", "SUB", 1), ("ASM", "USD10", 1), ("ASM", "EUR10", 1))
    data = api_cost(c)
    assert data["missing_rates"] == {"USD10": "USD"}
    assert data["incomplete"] is True
    assert Decimal(data["unit_cost"]) == 10
    login(c)
    page = c.get("/pn/ASM/bom").text
    assert "(incompleto)" in page and "USD10 (USD)" in page


def test_single_foreign_part_is_reported_in_eur(ctx):
    c, e = ctx
    add_rate(e)
    data = api_cost(c, "USD10")
    assert (Decimal(data["unit_cost"]), data["valuta"]) == (Decimal("8"), "EUR")


def test_zero_and_missing_cost_are_reported(ctx):
    c, e = ctx
    bom(e, ("ASM", "ZERO", 1), ("ASM", "NONE", 1))
    data = api_cost(c)
    assert data["zero_cost_pns"] == ["ZERO"] and data["missing_cost_pns"] == ["NONE"]
    login(c)
    assert "Costo zero: 1" in c.get("/pn/ASM/bom").text


@pytest.mark.parametrize("raw,expected", [
    ("12,50", "12.50"), ("12.50", "12.50"), ("1.234,56", "1234.56"), ("1,234.56", "1234.56"),
    ("0,003", "0.003"), ("0.003", "0.003"), ("€ 7", "7"), ("", None)])
def test_price_parser(raw, expected):
    assert parse_number(raw) == (None if expected is None else Decimal(expected))


@pytest.mark.parametrize("raw", ["1.234", "abc", "12,5,0", "$ 3"])
def test_price_parser_rejects(raw):
    with pytest.raises(ValueError):
        parse_number(raw)


def test_edit_keeps_price_when_unreadable(ctx):
    c, e = ctx
    login(c)
    r = c.post("/pn/EUR10/edit", data={"costo_standard": "abc", "valuta": "EUR"}, follow_redirects=False)
    assert r.status_code == 400
    r = c.post("/pn/EUR10/edit", data={"costo_standard": "0,0042", "valuta": "EUR"}, follow_redirects=False)
    assert r.status_code == 303
    with Session(e) as db:
        assert db.get(PartNumber, "EUR10").costo_standard == Decimal("0.0042")


def test_csv_import_reports_bad_price(ctx):
    c, e = ctx
    login(c)
    body = CSV_HEAD + "EL;CBR;1;a;EL-CBR-0100-1;0,0042\nEL;CBR;1;b;EL-CBR-0101-1;n.d.\n"
    data = c.post("/admin/pn/import", files={"file": ("t.csv", body.encode(), "text/csv")}).json()
    assert [x["codice"] for x in data["errors"]] == ["EL-CBR-0101-1"]
    with Session(e) as db:
        assert db.get(PartNumber, "EL-CBR-0100-1").costo_standard == Decimal("0.0042")


def test_write_api_accepts_six_decimals(ctx):
    c, e = ctx
    login(c)
    c.post("/admin/abbreviations/add", data={"kind": "CAT", "name": "E", "abbr": "EL"})
    c.post("/admin/abbreviations/add", data={"kind": "TIPO", "name": "B", "abbr": "CBR"})
    def post(value, key):
        return c.post("/api/v1/parts", json={"cat_abbr": "EL", "tipo_abbr": "CBR", "rev": "1", "descrizione": key, "costo_standard": value},
                      headers={"Authorization": "Bearer test-write", "Idempotency-Key": key})
    r = post("0.001234", "cost-key-01")
    assert r.status_code == 200, r.text
    assert post("0.0012345", "cost-key-02").status_code == 422
    with Session(e) as db:
        assert db.get(PartNumber, r.json()["pn"]).costo_standard == Decimal("0.001234")


def test_rates_page_requires_login(ctx):
    c, e = ctx
    assert c.get("/admin/rates", follow_redirects=False).headers["location"] == "/login"
    good = {"currency": "USD", "rate_to_eur": "0,8", "ref_date": "2026-12-31"}
    assert c.post("/admin/rates", data=good, follow_redirects=False).headers["location"] == "/login"
    with Session(e) as db:
        assert db.get(ExchangeRate, "USD") is None


def test_rates_page_saves_updates_and_rejects(ctx):
    c, e = ctx
    login(c)
    assert "senza cambio: USD" in c.get("/admin/rates").text
    good = {"currency": "usd", "rate_to_eur": "0,8", "ref_date": "2026-12-31"}
    assert c.post("/admin/rates", data=good, follow_redirects=False).status_code == 303
    assert c.post("/admin/rates", data=good | {"rate_to_eur": "0,9"}, follow_redirects=False).status_code == 303
    for bad in [{"currency": "EUR"}, {"currency": "US"}, {"rate_to_eur": "0"}, {"rate_to_eur": "x"}, {"rate_to_eur": ""},
                {"ref_date": "ieri"}, {"ref_date": "2999-01-01"}]:
        assert c.post("/admin/rates", data=good | bad, follow_redirects=False).status_code == 400, bad
    with Session(e) as db:
        assert db.get(ExchangeRate, "USD").rate_to_eur == Decimal("0.9")
    assert "senza cambio" not in c.get("/admin/rates").text


def test_all_pages_render(ctx):
    c, _ = ctx
    login(c)
    for path in ["/", "/pn", "/pn/new", "/pn/RES", "/pn/RES/edit", "/pn/ASM/bom", "/suppliers", "/admin/abbreviations",
                 "/admin/checks", "/admin/rates"]:
        assert c.get(path).status_code == 200, path


def test_documents_are_excluded_from_costs_and_mass(ctx):
    c, e = ctx
    with Session(e) as db:
        db.add_all([Abbreviation(kind="TIPO", name="Schema", abbr="SCH", is_document=True),
                    Abbreviation(kind="TIPO", name="Board", abbr="CBR")])
        doc = part("EL-SCH-0001-1-")
        doc.tipo_abbr = "SCH"
        db.add(doc)
        db.commit()
    bom(e, ("ASM", "EUR10", 1), ("ASM", "EL-SCH-0001-1-", 1))
    data = api_cost(c)
    assert Decimal(data["unit_cost"]) == 10 and data["missing_cost_pns"] == [] and data["incomplete"] is False
    login(c)
    page = c.get("/pn/ASM/bom").text
    assert ">Documento</td>" in page and "(incompleto)" not in page
    with Session(e) as db:
        assert compute_physical_rollup(db, "ASM", "massa_secco_g", {}, []).missing_pns == {"EUR10"}
        type_id = db.query(Abbreviation.id).filter(Abbreviation.abbr == "SCH").scalar()
        cat_free = db.query(Abbreviation.id).filter(Abbreviation.abbr == "CBR").scalar()
    c.post("/admin/abbreviations/add", data={"kind": "CAT", "name": "E", "abbr": "EL"})
    assert c.get("/admin/abbreviations").text.count('/document"') == 2  # solo i due TIPO, non la CAT
    checks = c.get("/admin/checks").text
    assert "EL-SCH-0001-1-" not in checks and "/pn/NONE" in checks
    # riportato ad articolo fisico, torna a contare
    c.post(f"/admin/abbreviations/{type_id}/document", data={"is_document": "false"})
    assert api_cost(c)["missing_cost_pns"] == ["EL-SCH-0001-1-"]
    c.post(f"/admin/abbreviations/{cat_free}/document", data={"is_document": "true"})
    assert api_cost(c, "EUR10")["unit_cost"] == "0.00"


def test_document_flag_requires_login(ctx):
    c, e = ctx
    with Session(e) as db:
        db.add(Abbreviation(id=900, kind="TIPO", name="Schema", abbr="SCH"))
        db.commit()
    c.post("/admin/abbreviations/900/document", data={"is_document": "true"}, follow_redirects=False)
    with Session(e) as db:
        assert db.get(Abbreviation, 900).is_document is False


@pytest.mark.skipif(not POSTGRES, reason="Requires isolated PostgreSQL compose")
def test_document_flag_migration_keeps_owner_choice():
    engine = make_engine()
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE abbreviations DROP COLUMN is_document"))
        for kind, abbr in [("TIPO", "SCH"), ("TIPO", "SPCB"), ("TIPO", "HAR"), ("CAT", "SCH")]:
            conn.execute(text("INSERT INTO abbreviations (kind,name,abbr) VALUES (:k,:a,:a)"), {"k": kind, "a": abbr})
    ensure_schema(engine)
    marked = "SELECT kind || abbr FROM abbreviations WHERE is_document ORDER BY 1"
    with engine.begin() as conn:
        assert conn.execute(text(marked)).scalars().all() == ["TIPOSCH", "TIPOSPCB"]
        conn.execute(text("UPDATE abbreviations SET is_document = FALSE WHERE abbr = 'SPCB'"))
    ensure_schema(engine)
    with engine.begin() as conn:
        assert conn.execute(text(marked)).scalars().all() == ["TIPOSCH"]
    engine.dispose()


@pytest.mark.skipif(not POSTGRES, reason="Requires isolated PostgreSQL compose")
def test_migration_from_old_schema_is_idempotent():
    engine = make_engine()
    Base.metadata.create_all(engine)
    added = ["massa_secco_g", "peso_acqua_g", "volume_cm3", "dim_lunghezza_mm", "dim_larghezza_mm", "dim_altezza_mm",
             "proprieta_fonte", "proprieta_data", "proprieta_note"]
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE exchange_rates"))
        for name in added:
            conn.execute(text(f"ALTER TABLE part_numbers DROP COLUMN {name}"))
        conn.execute(text("ALTER TABLE part_numbers ALTER COLUMN costo_standard TYPE NUMERIC(12, 2)"))
        for pn, value in [("A", "12.34"), ("B", "9999999999.99"), ("C", None)]:
            conn.execute(text("INSERT INTO part_numbers (pn,cat_abbr,tipo_abbr,progressivo,rev,val,classificazione,costo_standard,valuta,stato) "
                              "VALUES (:p,'EL','CBR',1,'1','','BUY',:v,'EUR','BOZZA')"), {"p": pn, "v": value})
    for _ in range(2):
        Base.metadata.create_all(engine)
        ensure_schema(engine)
    with Session(engine) as db:
        assert [db.get(PartNumber, p).costo_standard for p in "ABC"] == [Decimal("12.34"), Decimal("9999999999.99"), None]
        db.add(part("D", Decimal("0.003")))
        db.commit()
        db.expire_all()
        assert db.get(PartNumber, "D").costo_standard == Decimal("0.003")
    engine.dispose()
