from sqlalchemy import BigInteger, LargeBinary, String, Integer, DateTime, Date, ForeignKey, Numeric, UniqueConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func
from sqlalchemy import Boolean, false
from sqlalchemy import Numeric, ForeignKey
from sqlalchemy.orm import relationship

from db import Base

from decimal import Decimal
from datetime import datetime, date

from sqlalchemy.orm import joinedload



class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped["DateTime"] = mapped_column(DateTime(timezone=True), server_default=func.now())

class Abbreviation(Base):
    __tablename__ = "abbreviations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # CAT o TIPO
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    abbr: Mapped[str] = mapped_column(String(20), nullable=False)
    # Solo per i TIPO: i P/N di questo tipo sono documenti (es. schemi), senza costo ne massa
    is_document: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())

    __table_args__ = (
        UniqueConstraint("kind", "name", name="uq_abbr_kind_name"),
        UniqueConstraint("kind", "abbr", name="uq_abbr_kind_abbr"),
    )

class PNSequence(Base):
    __tablename__ = "pn_sequences"
    scope: Mapped[str] = mapped_column(String(80), primary_key=True)  # es "EL|PCB"
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    note: Mapped[str | None] = mapped_column(Text)
    piva: Mapped[str | None] = mapped_column(String(40))
    indirizzo: Mapped[str | None] = mapped_column(String(250))
    citta: Mapped[str | None] = mapped_column(String(120))
    cap: Mapped[str | None] = mapped_column(String(20))
    nazione: Mapped[str | None] = mapped_column(String(80))
    sito_web: Mapped[str | None] = mapped_column(String(250))

    referente_nome: Mapped[str | None] = mapped_column(String(120))
    referente_email: Mapped[str | None] = mapped_column(String(200))
    referente_tel: Mapped[str | None] = mapped_column(String(50))
    iban: Mapped[str | None] = mapped_column(String(60))
    payment_terms: Mapped[str | None] = mapped_column(String(80))



class PartNumber(Base):
    __tablename__ = "part_numbers"
    pn: Mapped[str] = mapped_column(String(80), primary_key=True)

    cat_abbr: Mapped[str] = mapped_column(String(20), nullable=False)
    tipo_abbr: Mapped[str] = mapped_column(String(20), nullable=False)
    progressivo: Mapped[int] = mapped_column(Integer, nullable=False)

    rev: Mapped[str] = mapped_column(String(20), nullable=False)
    val: Mapped[str] = mapped_column(String(50), nullable=False)

    descrizione: Mapped[str | None] = mapped_column(String(500))

    classificazione: Mapped[str] = mapped_column(String(20), nullable=False, default="BUY")  # MAKE/BUY/STANDARD
    costo_standard: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))  # 6 decimali: componenti sotto il centesimo
    valuta: Mapped[str] = mapped_column(String(10), nullable=False, default="EUR")

    supplier_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("suppliers.id"))
    supplier_pn: Mapped[str | None] = mapped_column(String(120))

    stato: Mapped[str] = mapped_column(String(20), nullable=False, default="BOZZA")  # BOZZA/REVISIONE/RILASCIATO/OBSOLETO

    created_at: Mapped["DateTime"] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped["DateTime"] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier")

    unita_misura: Mapped[str | None] = mapped_column(String(20))
    lead_time_giorni: Mapped[int | None] = mapped_column(Integer)
    moq: Mapped[int | None] = mapped_column(Integer)

    link: Mapped[str | None] = mapped_column(String(500))
    note: Mapped[str | None] = mapped_column(Text)

    # Proprieta fisiche (per bilancio masse e galleggiamento)
    massa_secco_g: Mapped[Decimal | None] = mapped_column(Numeric(12, 1))      # massa in aria [g]
    peso_acqua_g: Mapped[Decimal | None] = mapped_column(Numeric(12, 1))       # peso apparente in acqua dolce [g]; negativo = galleggia
    volume_cm3: Mapped[Decimal | None] = mapped_column(Numeric(14, 1))         # volume spostato [cm3]
    dim_lunghezza_mm: Mapped[Decimal | None] = mapped_column(Numeric(10, 1))
    dim_larghezza_mm: Mapped[Decimal | None] = mapped_column(Numeric(10, 1))   # per i cilindri: diametro
    dim_altezza_mm: Mapped[Decimal | None] = mapped_column(Numeric(10, 1))     # per i cilindri: diametro
    proprieta_fonte: Mapped[str | None] = mapped_column(String(20))            # MISURATO/CAD/DATASHEET/STIMATO
    proprieta_data: Mapped[date | None] = mapped_column(Date)
    proprieta_note: Mapped[str | None] = mapped_column(Text)


class PNHistory(Base):
    __tablename__ = "pn_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pn: Mapped[str] = mapped_column(String(80), ForeignKey("part_numbers.pn"), nullable=False)
    ts: Mapped["DateTime"] = mapped_column(DateTime(timezone=True), server_default=func.now())
    user: Mapped[str] = mapped_column(String(50), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    details_json: Mapped[str | None] = mapped_column(Text)



class BOMItem(Base):
    __tablename__ = "bom_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    parent_pn: Mapped[str] = mapped_column(String, ForeignKey("part_numbers.pn", ondelete="CASCADE"), nullable=False)
    child_pn: Mapped[str] = mapped_column(String, ForeignKey("part_numbers.pn", ondelete="RESTRICT"), nullable=False)

    qty: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    scrap_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    notes: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # opzionale: relazioni (comode nei template)
    parent: Mapped["PartNumber"] = relationship("PartNumber", foreign_keys=[parent_pn])
    child: Mapped["PartNumber"] = relationship("PartNumber", foreign_keys=[child_pn])

class ExchangeRate(Base):
    """Cambio verso EUR inserito a mano: quanti euro vale 1 unita della valuta."""
    __tablename__ = "exchange_rates"
    currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_to_eur: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)
    ref_date: Mapped[date] = mapped_column(Date, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(50), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PurchaseTag(Base):
    """Voci con cui si classificano le righe di spesa: categorie e progetti o commesse."""
    __tablename__ = "purchase_tags"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)  # CATEGORIA o PROGETTO
    name: Mapped[str] = mapped_column(String(80), nullable=False)

    __table_args__ = (UniqueConstraint("kind", "name", name="uq_purchase_tag"),)


class PurchaseDocument(Base):
    """Fattura, nota di credito o altra spesa. Gli importi sono nella valuta del documento, IVA esclusa."""
    __tablename__ = "purchase_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    supplier_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("suppliers.id"))
    counterparty: Mapped[str] = mapped_column(String(200), nullable=False)
    number: Mapped[str | None] = mapped_column(String(80))
    doc_date: Mapped[date] = mapped_column(Date, nullable=False)
    received_date: Mapped[date | None] = mapped_column(Date)
    vat_regime: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    rate_to_eur: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)  # cambio fissato sul documento
    extra_cost: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)   # spedizione e dazi, ripartiti sulle righe
    declared_net: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))          # imponibile scritto sul documento
    vat_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    paid_on: Mapped[date | None] = mapped_column(Date)
    sent_on: Mapped[date | None] = mapped_column(Date)                            # consegna allo studio contabile
    file_ref: Mapped[str | None] = mapped_column(String(500))
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    lines: Mapped[list["PurchaseLine"]] = relationship(
        "PurchaseLine", back_populates="document", cascade="all, delete-orphan",
        order_by="(PurchaseLine.line_no, PurchaseLine.id)")


class PurchaseLine(Base):
    __tablename__ = "purchase_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(Integer, ForeignKey("purchase_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    supplier_code: Mapped[str | None] = mapped_column(String(120))
    mpn: Mapped[str | None] = mapped_column(String(120))
    manufacturer: Mapped[str | None] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    customer_ref: Mapped[str | None] = mapped_column(String(300))
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    category_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("purchase_tags.id"))
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("purchase_tags.id"))
    pn: Mapped[str | None] = mapped_column(String(80), ForeignKey("part_numbers.pn"), index=True)
    # ARTICOLO: la riga e proprio quel P/N. MATERIALE: la riga serve a costruire quel P/N.
    pn_use: Mapped[str | None] = mapped_column(String(10))

    document: Mapped["PurchaseDocument"] = relationship("PurchaseDocument", back_populates="lines")
    category: Mapped["PurchaseTag | None"] = relationship("PurchaseTag", foreign_keys=[category_id])
    project: Mapped["PurchaseTag | None"] = relationship("PurchaseTag", foreign_keys=[project_id])


class PurchaseFile(Base):
    """File di una spesa, arrivato dalla posta o caricato a mano, conservato com'e."""
    __tablename__ = "purchase_files"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)  # None: mail senza allegato utile
    source: Mapped[str] = mapped_column(String(10), nullable=False)            # POSTA o MANUALE
    sender: Mapped[str | None] = mapped_column(String(300))
    subject: Mapped[str | None] = mapped_column(String(300))
    received_date: Mapped[date] = mapped_column(Date, nullable=False)
    # DA_REGISTRARE: nessun documento. DA_CONTROLLARE: documento creato in automatico. REGISTRATO, SCARTATO.
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    message: Mapped[str | None] = mapped_column(String(500))
    document_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("purchase_documents.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SalesInvoice(Base):
    """Fattura emessa, nota di credito emessa o altro ricavo. Importi positivi, in EUR."""
    __tablename__ = "sales_invoices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)              # FATTURA, NOTA_CREDITO, ALTRO
    customer: Mapped[str] = mapped_column(String(200), nullable=False)
    number: Mapped[str | None] = mapped_column(String(80))
    doc_date: Mapped[date] = mapped_column(Date, nullable=False)
    vat_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    payable: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)   # quanto deve arrivare: IVA compresa, senza ritenute e split payment
    due_date: Mapped[date | None] = mapped_column(Date)
    collected: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=Decimal(0))
    collected_on: Mapped[date | None] = mapped_column(Date)                    # data dell'ultimo incasso
    note: Mapped[str | None] = mapped_column(Text)
    file_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("purchase_files.id"))
    created_by: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    lines: Mapped[list["SalesLine"]] = relationship("SalesLine", back_populates="invoice", cascade="all, delete-orphan", order_by="SalesLine.id")


class SalesLine(Base):
    __tablename__ = "sales_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(Integer, ForeignKey("sales_invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)    # IVA esclusa
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("purchase_tags.id"))

    invoice: Mapped["SalesInvoice"] = relationship("SalesInvoice", back_populates="lines")
    project: Mapped["PurchaseTag | None"] = relationship("PurchaseTag")


class MailState(Base):
    """Fino a quale messaggio si e letta la casella delle fatture, ed esito dell'ultimo controllo."""
    __tablename__ = "mail_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger)
    last_uid: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_ok: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(300))


class PNWriteRequest(Base):
    __tablename__ = "pn_write_requests"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    pn: Mapped[str] = mapped_column(String(80), ForeignKey("part_numbers.pn"), nullable=False)
