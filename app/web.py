"""Motore dei template condiviso da main.py e dai router con pagine."""
from fastapi.templating import Jinja2Templates

from numbers_it import fmt_decimal, fmt_euro

templates = Jinja2Templates(directory="templates")
templates.env.filters["dec"] = fmt_decimal
templates.env.filters["eur"] = fmt_euro
# valore per i campi dei form: virgola decimale, cosi "1,234" non viene riletto come 1234
templates.env.filters["dec_input"] = lambda v, n=6: "" if v is None else fmt_decimal(v, n, 0).replace(".", ",")
