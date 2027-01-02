"""Lettura di una cartella di documenti (montata in sola lettura): fatture elettroniche e PDF riconosciuti.

I file non vengono mai toccati. Quelli non riconosciuti non entrano nel database: la pagina ne
mostra i nomi, cosi si vede che cosa resta fuori.
"""
from __future__ import annotations

import logging
import os
import pathlib
import time
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Session

from models import PurchaseFile
from purchase_inbox import MAX_FILE, store_file

log = logging.getLogger("uvicorn.error")
MAX_FILES = 5000
SETTLE = 60  # secondi: un file appena scritto potrebbe essere ancora in copia


@dataclass
class State:
    seen: dict[str, tuple[float, int]] = field(default_factory=dict)
    unread: dict[str, str] = field(default_factory=dict)  # percorso -> motivo
    error: str | None = None


state = State()


def folder() -> pathlib.Path | None:
    raw = os.environ.get("PN_FOLDER", "").strip()
    return pathlib.Path(raw) if raw else None


def _candidates(root: pathlib.Path):
    count = 0
    for base, dirs, names in os.walk(root, onerror=_raise):
        dirs[:] = sorted(d for d in dirs if d[0] not in ".@")
        has_xml = any(n.lower().endswith(".xml") for n in names)
        for name in sorted(names):
            ext = name.lower().rsplit(".", 1)[-1]
            # accanto agli XML i PDF sono la copia leggibile delle stesse fatture
            if name.startswith(".") or not (ext in ("xml", "zip", "p7m") or (ext == "pdf" and not has_xml)):
                continue
            count += 1
            if count > MAX_FILES:
                raise OSError("troppi file")
            yield pathlib.Path(base, name)


def _raise(error: OSError):
    raise error


def check_folder(db: Session, root: pathlib.Path, st: State = state) -> int:
    """Registra i file nuovi o cambiati e restituisce quanti sono entrati."""
    added, present = 0, set()
    last = db.query(func.max(PurchaseFile.id)).scalar() or 0
    try:
        for path in _candidates(root):
            info = path.stat()
            key, mark = str(path.relative_to(root)), (info.st_mtime, info.st_size)
            present.add(key)
            if st.seen.get(key) == mark or time.time() - info.st_mtime < SETTLE:
                continue
            st.unread.pop(key, None)
            if path.suffix.lower() in (".zip", ".p7m"):
                st.unread[key] = "archivio o file firmato, da aprire a mano"
            elif info.st_size > MAX_FILE:
                st.unread[key] = "oltre 15 MB"
            else:
                try:
                    row = store_file(db, filename=path.name, content=path.read_bytes(), source="CARTELLA", received=date.min,
                                     who="cartella", sender=key, only_known=True)
                    if row is None and key.lower().endswith(".pdf"):
                        st.unread[key] = "non riconosciuto"
                    if row is not None and row.id > last:
                        added, last = added + 1, row.id
                except OSError:
                    raise
                except Exception:  # un file rovinato non deve fermare gli altri
                    db.rollback()
                    log.exception("Cartella: file non elaborato")
                    st.unread[key] = "non leggibile"
            st.seen[key] = mark
        for gone in set(st.seen) - present:
            st.seen.pop(gone)
            st.unread.pop(gone, None)
        st.error = None
    except OSError as e:
        db.rollback()
        st.error = f"Cartella dei documenti non leggibile ({type(e).__name__})."
        log.warning("Cartella: %s", st.error)
    return added
