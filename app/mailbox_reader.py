"""Lettura periodica della casella delle fatture.

La casella si apre in sola lettura (EXAMINE) e i messaggi si scaricano con PEEK: nessuna mail
viene segnata come letta, spostata o cancellata. Senza PN_MAIL_USER e PN_MAIL_PASSWORD e spenta.
Lo stesso giro legge anche la cartella dei documenti (PN_FOLDER), se configurata.
"""
from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import os
import re
import ssl
import threading
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session

import folder_reader
from models import MailState
from purchase_inbox import NO_RATE, link_suppliers, retry_waiting, store_file

log = logging.getLogger("uvicorn.error")
MAX_MAIL = 40 * 1024 * 1024
MIN_IMAGE = 50 * 1024          # sotto questa misura e quasi sempre il logo di una firma
MIN_INLINE_IMAGE = 500 * 1024  # dentro il testo della mail: si tiene solo se sembra una foto
wake = threading.Event()


def settings() -> dict | None:
    user, password = os.environ.get("PN_MAIL_USER", "").strip(), os.environ.get("PN_MAIL_PASSWORD", "")
    if not user or not password:
        return None
    return {"host": os.environ.get("PN_MAIL_HOST", "").strip() or "imaps.aruba.it", "user": user, "password": password}


def connect(cfg: dict):
    box = imaplib.IMAP4_SSL(cfg["host"], 993, ssl_context=ssl.create_default_context(), timeout=60)
    box.login(cfg["user"], cfg["password"])
    return box


def attachments(msg) -> list[tuple[str, bytes]]:
    """Documenti della mail. Le immagini contano solo se non c'e altro: una foto di uno scontrino,
    non il logo della firma accanto alla fattura."""
    documents, images = [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        kind, ext = part.get_content_type(), name.lower().rsplit(".", 1)[-1]
        is_image = kind in ("image/jpeg", "image/png")
        if not (kind == "application/pdf" or ext in ("pdf", "xml", "p7m") or is_image):
            continue
        data = part.get_payload(decode=True) or b""
        if is_image:
            if len(data) >= (MIN_INLINE_IMAGE if part["content-id"] else MIN_IMAGE):
                images.append((name or "immagine", data))
        elif data:
            documents.append((name or "fattura.pdf", data))
    return documents or images


def _mail_date(msg) -> date:
    try:
        value = msg["date"].datetime.date()
    except (AttributeError, TypeError, ValueError, IndexError):
        return date.today()
    return min(value, date.today())


def _ok(reply):
    status, data = reply
    if status != "OK":
        raise imaplib.IMAP4.error("risposta inattesa della casella")
    return data


def _store_message(db: Session, account: str, uid: int, validity: int, raw: bytes | None) -> None:
    unique = f"{account}|{validity}|{uid}"
    if raw is None:
        store_file(db, filename="mail troppo grande", content=None, source="POSTA", received=date.today(), who="posta", unique=unique)
        return
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    meta = dict(source="POSTA", who="posta", received=_mail_date(msg), sender=str(msg.get("from", "")), subject=str(msg.get("subject", "")))
    files = attachments(msg)
    for name, data in files:
        store_file(db, filename=name, content=data, unique=f"{unique}|{name}", **meta)
    if not files:
        store_file(db, filename="mail senza allegato", content=None, unique=unique, **meta)


def check_mail(db: Session, cfg: dict, open_box=connect) -> int:
    """Legge i messaggi nuovi e restituisce quanti sono. Riprende dall'ultimo salvato."""
    state = db.query(MailState).filter_by(account=cfg["user"]).first()
    if state is None:
        state = MailState(account=cfg["user"], last_uid=0)
        db.add(state)
        db.commit()
    count = 0
    try:
        box = open_box(cfg)
        try:
            _ok(box.select("INBOX", readonly=True))
            validity = int(box.response("UIDVALIDITY")[1][0])
            if state.uidvalidity != validity:  # casella ricreata: la numerazione riparte, i doppioni li ferma l'hash
                state.uidvalidity, state.last_uid = validity, 0
            found = _ok(box.uid("SEARCH", None, f"UID {state.last_uid + 1}:*"))
            uids = sorted(u for u in map(int, (found[0] or b"").split()) if u > state.last_uid)
            for uid in uids:
                head = _ok(box.uid("FETCH", str(uid), "(RFC822.SIZE)"))
                size = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(h if isinstance(h, bytes) else h[0] for h in head if h))
                raw = None
                if size and int(size[1]) <= MAX_MAIL:
                    body = _ok(box.uid("FETCH", str(uid), "(BODY.PEEK[])"))
                    raw = next((b[1] for b in body if isinstance(b, tuple)), None)
                try:
                    _store_message(db, cfg["user"], uid, validity, raw)
                except Exception:  # una mail malformata non deve fermare le successive
                    db.rollback()
                    log.exception("Posta: messaggio %s non elaborato", uid)
                    store_file(db, filename="mail non leggibile", content=None, source="POSTA", received=date.today(),
                               who="posta", unique=f"{cfg['user']}|{validity}|{uid}")
                state.last_uid = uid
                db.commit()
                count += 1
        finally:
            try:
                box.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
        state.last_ok, state.last_error = datetime.now(timezone.utc), None
    except (OSError, imaplib.IMAP4.error) as e:
        db.rollback()
        # il testo del server puo contenere il nome utente: si tiene solo il tipo di problema
        state.last_error = "Accesso rifiutato o risposta inattesa: controlla utente e password." if isinstance(e, imaplib.IMAP4.error) \
            else f"Casella non raggiungibile ({type(e).__name__})."
        log.warning("Posta: %s", state.last_error)
    db.commit()
    return count


def _loop(make_session, cfg: dict | None, seconds: int) -> None:
    reasons = ()  # al primo giro si rilegge tutto cio che la versione o la configurazione precedente non leggeva
    while True:
        wake.clear()
        try:
            with make_session() as db:
                now, reasons = reasons, (NO_RATE,)  # un file che fa fallire la rilettura non blocca i giri seguenti
                retry_waiting(db, *now)
                link_suppliers(db)
                if cfg is not None:
                    check_mail(db, cfg)
                if (root := folder_reader.folder()) is not None:
                    folder_reader.check_folder(db, root)
        except Exception:
            log.exception("Posta e cartella: controllo fallito, riprovo al prossimo giro")
        wake.wait(seconds)


def start(make_session) -> bool:
    cfg = settings()
    if cfg is None and folder_reader.folder() is None:
        return False
    raw = os.environ.get("PN_MAIL_MINUTES", "").strip()
    minutes = max(int(raw), 5) if raw.isdecimal() else 15
    threading.Thread(target=_loop, args=(make_session, cfg, minutes * 60), name="posta", daemon=True).start()
    return True
