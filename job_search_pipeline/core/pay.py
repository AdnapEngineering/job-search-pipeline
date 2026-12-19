"""Pay bands: reading them from a source's figures or a model's, and the Match % cap under compensation.min_salary.

Stage 3 caps the keyword score by the pay a source lists, and the AI review caps its own by that or the pay it read."""
import math
import re
from collections.abc import Mapping
from typing import Any

from job_search_pipeline.core.config import (
    CFG,
)

_LLM_CFG = CFG["llm_review"]

_COMP_CFG = CFG["compensation"]
BLOCKER_CAP = int(_LLM_CFG["blocker_cap"])

MIN_SALARY = float(_COMP_CFG["min_salary"])
PAY_MIDPOINT_MAX_CAP = float(_COMP_CFG["pay_midpoint_max_cap"])
PAY_MIDPOINT_PENALTY = int(_COMP_CFG["pay_midpoint_penalty"])
# With pay_floor_taper_from set (below min_salary), a band topping out between the two is capped on a
# straight line from BLOCKER_CAP (at taper_from) to 100 (at min_salary) instead of dropping to the cap at once
PAY_FLOOR_TAPER_FROM = float(_COMP_CFG["pay_floor_taper_from"])
HOURS_PER_YEAR = 2080

Band = tuple[float, float]  # (lowest, highest) annual base pay


_PAY_STR_RE = re.compile(
    r"^\$?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*([kK])?"
    r"(?:\s*(?:/\s*|per\s+)?(hr|hour|hourly|yr|year|annual|annually|usd))?\s*$",
    re.IGNORECASE,
)


def _raw_pay(v: Any) -> tuple[float | None, str | None]:
    """(positive finite float, 'hour'|'year'|None), or (None, None) when unparseable."""
    if isinstance(v, bool) or v is None:
        return None, None
    unit = None
    if isinstance(v, str):
        m = _PAY_STR_RE.match(v)
        if not m:
            return None, None
        n = float(m.group(1).replace(",", ""))
        if m.group(2):
            n *= 1000
            unit = "year"
        period = (m.group(3) or "").lower()
        if period in ("hr", "hour", "hourly"):
            unit = "hour"
        elif period in ("yr", "year", "annual", "annually"):
            unit = "year"
    else:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return None, None
    if not math.isfinite(n) or n <= 0:
        return None, None
    return n, unit


def band_from_pair(raw_min: Any, raw_max: Any) -> Band | None:
    hi, hi_unit = _raw_pay(raw_max)
    if hi is None:
        return None
    lo, lo_unit = _raw_pay(raw_min)
    if lo is None:
        lo, lo_unit = hi, hi_unit
    if lo_unit is None and hi_unit is None:
        lo, hi = min(lo, hi), max(lo, hi)
        return (lo * HOURS_PER_YEAR, hi * HOURS_PER_YEAR) if hi < 1000 else (lo, hi)
    lo_unit, hi_unit = lo_unit or hi_unit, hi_unit or lo_unit
    if lo_unit == "hour" or (lo_unit is None and lo < 1000):
        lo *= HOURS_PER_YEAR
    if hi_unit == "hour" or (hi_unit is None and hi < 1000):
        hi *= HOURS_PER_YEAR
    return min(lo, hi), max(lo, hi)


def pay_band(obj: Mapping[str, Any], salary: Any) -> Band | None:
    """(min, max) annual base pay: the feed's structured salary when present, else what the model read."""
    if isinstance(salary, dict):
        band = band_from_pair(salary.get("min"), salary.get("max"))
        if band:
            return band
    return band_from_pair(obj.get("pay_min"), obj.get("pay_max"))


def below_pay_midpoint(pay: Band | None) -> bool:
    """Band midpoint under the salary floor, unless the top of the band reaches pay_midpoint_max_cap."""
    if MIN_SALARY <= 0 or not pay:
        return False
    return (pay[0] + pay[1]) / 2 < MIN_SALARY and (PAY_MIDPOINT_MAX_CAP <= 0 or pay[1] < PAY_MIDPOINT_MAX_CAP)


def below_pay_floor(pay: Band | None) -> bool:
    return MIN_SALARY > 0 and pay is not None and pay[1] < MIN_SALARY


def pay_floor_cap(pay: Band | None) -> int:
    """Highest Match % a band topping out below min_salary may keep (100 when the floor does not apply)."""
    if pay is None or not below_pay_floor(pay):
        return 100
    if not 0 < PAY_FLOOR_TAPER_FROM < MIN_SALARY or pay[1] <= PAY_FLOOR_TAPER_FROM:
        return BLOCKER_CAP
    share = (pay[1] - PAY_FLOOR_TAPER_FROM) / (MIN_SALARY - PAY_FLOOR_TAPER_FROM)
    return round(BLOCKER_CAP + (100 - BLOCKER_CAP) * share)


def listed_pay_cap(salary: Any) -> int:
    """pay_floor_cap for the pay a source lists ({"min", "max"}), or 100 when it gives no top."""
    return pay_floor_cap(pay_band({}, salary))
