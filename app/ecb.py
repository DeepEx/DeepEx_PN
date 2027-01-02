"""Cambio di riferimento della BCE alla data di un documento. Alla BCE si mandano solo valuta e date."""
from __future__ import annotations

import csv
import io
import re
import urllib.request
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

URL = "https://data-api.ecb.europa.eu/service/data/EXR/D.{cur}.EUR.SP00.A?startPeriod={start}&endPeriod={end}&format=csvdata&detail=dataonly"


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read(200_000).decode("utf-8")


def rate_to_eur(currency: str, day: date) -> tuple[Decimal, date] | None:
    """EUR per 1 unita di valuta e giorno della quotazione: l'ultima disponibile fino a quella data
    (nei festivi la BCE non quota). None se il cambio non c'e o il servizio non risponde."""
    if not re.fullmatch(r"[A-Z]{3}", currency) or currency == "EUR":
        return None
    try:
        text = fetch(URL.format(cur=currency, start=day - timedelta(days=10), end=day))
        quotes = [(date.fromisoformat(r["TIME_PERIOD"]), Decimal(r["OBS_VALUE"])) for r in csv.DictReader(io.StringIO(text)) if r["OBS_VALUE"]]
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation):
        return None
    quotes = [(d, v) for d, v in quotes if d <= day and v.is_finite() and v > 0]
    if not quotes:
        return None
    quoted_on, per_eur = max(quotes)  # la BCE scrive quante unita vale 1 EUR
    return (1 / per_eur).quantize(Decimal("0.00000001")), quoted_on
