
from __future__ import annotations
import hashlib, json
from decimal import Decimal
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from api_auth import require_write_token, require_service_token
from db import get_db
from models import Abbreviation, Supplier, PartNumber, PNWriteRequest
from pn import create_pn, create_pn_revision, lock_pn_writes

router = APIRouter()
Trimmed = Annotated[str, StringConstraints(strip_whitespace=True)]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20, pattern=r"^[A-Z0-9]+$")]
Revision = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20, pattern=r"^[A-Za-z0-9.]+$")]
Value = Annotated[str, StringConstraints(strip_whitespace=True, max_length=50, pattern=r"^[A-Za-z0-9._+]*$")]

class Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    descrizione: str = Field(min_length=1, max_length=500)
    classificazione: Literal["BUY","MAKE","STANDARD"] = "BUY"
    costo_standard: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=6)
    valuta: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    supplier_id: int | None = Field(default=None, gt=0)
    supplier_pn: str | None = Field(default=None, max_length=120)
    unita_misura: str | None = Field(default="pz", max_length=20)
    lead_time_giorni: int | None = Field(default=None, ge=0, le=2147483647)
    moq: int | None = Field(default=None, gt=0, le=2147483647)
    link: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=5000)

class NewPart(Metadata):
    cat_abbr: Code
    tipo_abbr: Code
    rev: Revision
    val: Value = ""

class NewRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_rev: Revision
    new_val: Value | None = None
    metadata: Metadata
    copy_bom: bool = False

def conflict(detail):
    return HTTPException(409, detail=detail)

def part_response(pn, replayed):
    return {"pn":pn,"stato":"BOZZA","replayed":replayed}

def validate_metadata(db, data):
    if data.supplier_id is not None and not db.get(Supplier, data.supplier_id):
        raise HTTPException(422, "Unknown supplier_id")

def run_once(db, key, operation, payload, action):
    lock_pn_writes(db)
    digest = hashlib.sha256(json.dumps([operation,payload.model_dump(mode="json")],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    prior = db.get(PNWriteRequest,key)
    if prior:
        if prior.fingerprint != digest:
            raise conflict("Idempotency-Key already used for a different request")
        # current record state, not an assertion that it remains draft
        obj = db.get(PartNumber,prior.pn)
        return {"pn":prior.pn,"stato":obj.stato,"replayed":True}
    try:
        obj = action()
        db.add(PNWriteRequest(key=key,fingerprint=digest,pn=obj.pn))
        db.commit()
        return part_response(obj.pn,False)
    except IntegrityError:
        db.rollback()
        raise conflict("PN collision; no record written")
    except ValueError as exc:
        db.rollback()
        raise conflict(str(exc))

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8,max_length=128,pattern=r"^[A-Za-z0-9._:-]+$")]

@router.get("/lookups",dependencies=[Depends(require_service_token)])
def lookup(db:Session=Depends(get_db)):
    abbreviations=db.scalars(select(Abbreviation).order_by(Abbreviation.kind,Abbreviation.abbr)).all()
    suppliers=db.scalars(select(Supplier).order_by(Supplier.id)).all()
    return {"categories":[{"id":a.abbr,"name":a.name} for a in abbreviations if a.kind=="CAT"],"types":[{"id":a.abbr,"name":a.name,"is_document":a.is_document} for a in abbreviations if a.kind=="TIPO"],"suppliers":[{"id":s.id,"name":s.name} for s in suppliers]}

@router.post("/parts",dependencies=[Depends(require_write_token)])
def add_part(data:NewPart,key:Key,db:Session=Depends(get_db)):
    def action():
        validate_metadata(db,data)
        for kind,abbr in [("CAT",data.cat_abbr),("TIPO",data.tipo_abbr)]:
            if not db.scalar(select(Abbreviation.id).where(Abbreviation.kind==kind,Abbreviation.abbr==abbr)):
                raise HTTPException(422,"Unknown "+kind+" abbreviation")
        same = [func.lower(PartNumber.descrizione)==data.descrizione.lower()]
        if data.supplier_pn and data.supplier_id:
            same.append((PartNumber.supplier_id==data.supplier_id)&(func.lower(PartNumber.supplier_pn)==data.supplier_pn.lower()))
        existing=db.scalars(select(PartNumber.pn).where(PartNumber.cat_abbr==data.cat_abbr,PartNumber.tipo_abbr==data.tipo_abbr,or_(*same))).all()
        if existing:
            raise conflict({"message":"Possible existing part; use revision or review", "pns":existing})
        if len(data.cat_abbr)+len(data.tipo_abbr)+len(data.rev)+len(data.val)+8>80:
            raise HTTPException(422,"PN too long")
        return create_pn(db=db,user="api-service",**data.model_dump())
    return run_once(db,key,"create",data,action)

@router.post("/parts/{pn}/revisions",dependencies=[Depends(require_write_token)])
def add_revision(pn:str,data:NewRevision,key:Key,db:Session=Depends(get_db)):
    def action():
        src=db.get(PartNumber,pn)
        if not src: raise HTTPException(404,"Part number not found")
        if src.stato=="OBSOLETO": raise conflict("Obsolete source")
        validate_metadata(db,data.metadata)
        val=src.val if data.new_val is None else data.new_val
        if data.new_rev==src.rev: raise conflict("New revision must differ")
        if len(src.cat_abbr)+len(src.tipo_abbr)+len(data.new_rev)+len(val)+max(4,len(str(src.progressivo)))+4>80:
            raise HTTPException(422,"PN too long")
        # reject equivalent family/revision/value even for imported legacy codes without trailing separator
        if db.scalar(select(PartNumber.pn).where(PartNumber.cat_abbr==src.cat_abbr,PartNumber.tipo_abbr==src.tipo_abbr,PartNumber.progressivo==src.progressivo,PartNumber.rev==data.new_rev,PartNumber.val==val)):
            raise conflict("Revision already exists")
        obj=create_pn_revision(db,"api-service",src,data.new_rev,new_val=val,copy_bom=data.copy_bom)
        for k,v in data.metadata.model_dump().items(): setattr(obj,k,v)
        return obj
    return run_once(db,key,"revision:"+pn,data,action)
