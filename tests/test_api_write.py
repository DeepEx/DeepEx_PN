
import os,sys,pathlib
os.environ.update(POSTGRES_USER='test',POSTGRES_PASSWORD='synthetic', POSTGRES_DB='synthetic',POSTGRES_HOST='localhost')
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'app'))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import Session
from api_v1 import router
from db import Base,get_db
from models import Abbreviation, PartNumber, Supplier, PNHistory, BOMItem
import pytest

@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv('DEEPEX_PN_API_TOKEN','test-read')
    monkeypatch.setenv('DEEPEX_PN_WRITE_TOKEN','test-write')
    if os.environ.get("PN_TEST_POSTGRES")=="1":
        engine=create_engine("postgresql+psycopg://synthetic:synthetic-test-only@pn-api-test-db:5432/pn_api_test")
        Base.metadata.drop_all(engine)
    else:
        engine=create_engine('sqlite+pysqlite://',poolclass=StaticPool,connect_args={'check_same_thread':False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Abbreviation(kind='CAT',abbr='EL',name='Electronics'),Abbreviation(kind='TIPO',abbr='CBR',name='Board'),Supplier(id=1,name='Synthetic supplier')])
        db.add(PartNumber(pn='EL-CBR-0031-2-b',cat_abbr='EL',tipo_abbr='CBR',progressivo=31,rev='2',val='b',descrizione='Synthetic board',classificazione='BUY',stato='RILASCIATO'))
        db.commit()
    def dep():
        with Session(engine) as db: yield db
    app=FastAPI();app.include_router(router);app.dependency_overrides[get_db]=dep
    yield TestClient(app),engine
    engine.dispose()

def headers(token='write',key='test-key-0001'):return {'Authorization':'Bearer test-'+token,'Idempotency-Key':key}
def payload(**kw):return dict(cat_abbr='EL',tipo_abbr='CBR',rev='1',val='',descrizione='New synthetic board',supplier_id=1,supplier_pn='SYN-123')|kw

def test_read_write_and_lookup(env,monkeypatch):
    c,_=env
    assert c.get('/api/v1/health').status_code==200
    assert c.get('/api/v1/lookups',headers=headers('read')).json()['categories'][0]['id']=='EL'
    assert c.post('/api/v1/parts',json=payload(),headers=headers('read')).status_code==401
    assert c.post('/api/v1/parts',json=payload()).status_code==401
    monkeypatch.delenv('DEEPEX_PN_WRITE_TOKEN')
    assert c.post('/api/v1/parts',json=payload(),headers=headers()).status_code==401
    monkeypatch.setenv('DEEPEX_PN_WRITE_TOKEN','test-read')
    assert c.post('/api/v1/parts',json=payload(),headers=headers('read')).status_code==401

def test_create_idempotent_and_collision(env):
    c,e=env
    r=c.post('/api/v1/parts',json=payload(),headers=headers())
    assert r.status_code==200,r.text
    assert r.json()=={'pn':'EL-CBR-0032-1-','stato':'BOZZA','replayed':False}
    assert c.post('/api/v1/parts',json=payload(),headers=headers()).json()['replayed']
    assert c.post('/api/v1/parts',json=payload(descrizione='other'),headers=headers()).status_code==409
    assert c.post('/api/v1/parts',json=payload(),headers=headers(key='test-key-0002')).status_code==409
    r=c.post('/api/v1/parts',json=payload(descrizione='Other',supplier_pn='SYN-456'),headers=headers(key='test-key-0003'))
    assert r.json()['pn']=='EL-CBR-0033-1-'
    with Session(e) as db: assert len(db.scalars(select(PartNumber)).all())==3

@pytest.mark.parametrize('bad',[dict(cat_abbr='XYZ'),dict(tipo_abbr='XYZ'),dict(rev=''),dict(val='a-b'),dict(supplier_id=55),dict(costo_standard='-1'),dict(stato='RILASCIATO')])
def test_validation(env,bad):
    c,e=env
    assert c.post('/api/v1/parts',json=payload(**bad),headers=headers()).status_code==422
    with Session(e) as db: assert len(db.scalars(select(PartNumber)).all())==1

def test_revision_new_suffix(env):
    c,e=env
    route='/api/v1/parts/EL-CBR-0031-2-b/revisions'
    data={'new_rev':'3','new_val':'c','metadata':{'descrizione':'New revision','supplier_id':1}}
    r=c.post(route,json=data,headers=headers())
    assert r.status_code==200,r.text
    assert r.json()['pn']=='EL-CBR-0031-3-c'
    assert c.post(route,json=data,headers=headers()).json()['replayed']
    assert c.post(route,json=data,headers=headers(key='test-key-0002')).status_code==409
    with Session(e) as db:
        assert db.get(PartNumber,'EL-CBR-0031-2-b').stato=='RILASCIATO'
        assert db.get(PartNumber,'EL-CBR-0031-3-c').stato=='BOZZA'
        assert len(db.scalars(select(PNHistory)).all())==2
        assert not db.scalars(select(BOMItem)).all()

@pytest.mark.skipif(os.environ.get("PN_TEST_POSTGRES")!="1", reason="Requires isolated PostgreSQL compose")
def test_concurrent_duplicate_and_allocation(env):
    from concurrent.futures import ThreadPoolExecutor
    c,e=env
    def create(i):
        return c.post("/api/v1/parts",json=payload(),headers=headers(key=f"race-key-{i:04d}"))
    with ThreadPoolExecutor(max_workers=8) as ex: results=list(ex.map(create,range(8)))
    assert sorted(r.status_code for r in results)==[200]+[409]*7
    def distinct(i):
        return c.post("/api/v1/parts",json=payload(descrizione=f"Synthetic {i}",supplier_pn=f"SYN-{i}"),headers=headers(key=f"distinct-key-{i:04d}"))
    with ThreadPoolExecutor(max_workers=8) as ex: results=list(ex.map(distinct,range(8)))
    assert all(r.status_code==200 for r in results)
    assert len({r.json()["pn"] for r in results})==8

def test_existing_get_routes(env):
    c,e=env
    pn="EL-CBR-0031-2-b"
    h=headers("read")
    assert c.get("/api/v1/parts/search",params={"q":"Synthetic"},headers=h).json()["items"][0]["pn"]==pn
    assert c.get("/api/v1/parts/"+pn,headers=h).json()["rev"]=="2"
    assert c.get("/api/v1/parts/"+pn+"/bom",headers=h).json()["count"]==0
    assert c.get("/api/v1/parts/"+pn+"/bom/recursive",headers=h).json()["items"]==[]
    assert c.get("/api/v1/parts/"+pn+"/cost",headers=h).status_code==200
    assert c.get("/api/v1/parts/"+pn).status_code==401
    assert c.get("/api/v1/parts/not-present",headers=h).status_code==404

def test_main_entrypoint_and_import_auth(env,monkeypatch):
    _,engine=env
    monkeypatch.chdir(pathlib.Path(__file__).resolve().parents[1]/"app")
    monkeypatch.setenv("SECRET_KEY","synthetic-session-only")
    from main import app
    def dep():
        with Session(engine) as db: yield db
    app.dependency_overrides[get_db]=dep
    try:
        c=TestClient(app)
        assert c.get("/api/v1/health").status_code==200
        assert c.get("/api/v1/lookups",headers=headers("read")).status_code==200
        for path in ["/admin/pn/import","/admin/abbreviations/import"]:
            assert c.post(path,files={"file":("test.csv", "test","text/csv")}).status_code==401
    finally:
        app.dependency_overrides.clear()

@pytest.mark.skipif(os.environ.get("PN_TEST_POSTGRES")!="1", reason="Requires isolated PostgreSQL compose")
def test_concurrent_idempotency_and_revision(env):
    from concurrent.futures import ThreadPoolExecutor
    c,e=env
    def create(_):
        return c.post("/api/v1/parts",json=payload(),headers=headers(key="same-key-0001"))
    with ThreadPoolExecutor(max_workers=8) as ex: results=list(ex.map(create,range(8)))
    assert all(r.status_code==200 for r in results)
    assert len({r.json()["pn"] for r in results})==1
    assert sum(not r.json()["replayed"] for r in results)==1
    def revision(_):
        return c.post("/api/v1/parts/EL-CBR-0031-2-b/revisions",json={"new_rev":"3","new_val":"c","metadata":{"descrizione":"new board"}},headers=headers(key="same-revision-0001"))
    with ThreadPoolExecutor(max_workers=8) as ex: results=list(ex.map(revision,range(8)))
    assert all(r.status_code==200 for r in results)
    assert len({r.json()["pn"] for r in results})==1
    assert sum(not r.json()["replayed"] for r in results)==1
    with Session(e) as db: assert len(db.scalars(select(PartNumber)).all())==3
@pytest.mark.skipif(os.environ.get("PN_TEST_POSTGRES")=="1", reason="MCP SDK installed in workstation venv")
def test_mcp_roundtrip_http(env):
    import asyncio,os,socket,sys,threading,time
    from pathlib import Path
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    import uvicorn
    c,e=env
    # actual isolated FastAPI router behind loopback, not a production service
    app=FastAPI();app.include_router(router)
    def dep():
        with Session(e) as db: yield db
    app.dependency_overrides[get_db]=dep
    sock=socket.socket()
    sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(app,log_level="critical",lifespan="off"))
    thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.05)
        assert server.started
        async def run():
            env2=dict(os.environ,DEEPEX_PN_BASE_URL=f"http://127.0.0.1:{port}",DEEPEX_PN_ALLOW_INSECURE_HTTP="1",DEEPEX_PN_ENABLE_WRITES="1")
            params=StdioServerParameters(command=sys.executable,args=[str(pathlib.Path(__file__).resolve().parents[1]/"pn_mcp.py")],env=env2)
            async with stdio_client(params) as (r,w):
                async with ClientSession(r,w) as session:
                    await session.initialize()
                    existing=await session.call_tool("get_part",{"pn":"EL-CBR-0031-2-b"})
                    assert not existing.is_error
                    failed=await session.call_tool("create_draft_part",{"data":payload(),"idempotency_key":"mcp-roundtrip-001"})
                    assert failed.is_error
                    created=await session.call_tool("create_draft_part",{"data":payload(),"idempotency_key":"mcp-roundtrip-001","confirm_write":True})
                    assert not created.is_error,created
                    readback=await session.call_tool("get_part",{"pn":"EL-CBR-0032-1-"})
                    assert not readback.is_error,readback
        asyncio.run(run())
        with Session(e) as db: assert db.get(PartNumber,"EL-CBR-0032-1-").stato=="BOZZA"
    finally:
        server.should_exit=True
        thread.join(timeout=10)
        sock.close()
