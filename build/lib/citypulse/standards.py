"""Indian standards the rules are built on.

- Drinking water: IS 10500:2012 (Bureau of Indian Standards), acceptable / permissible limits.
- Air quality: CPCB National Air Quality Index (NAQI) sub-index breakpoints for PM2.5 and PM10.
"""

from __future__ import annotations

# IS 10500:2012
WATER = {
    "ph": {"min": 6.5, "max": 8.5, "unit": "", "label": "pH"},
    "turbidity_ntu": {"acceptable": 1.0, "permissible": 5.0, "unit": "NTU", "label": "Turbidity"},
    "chlorine_mgl": {"min": 0.2, "max": 1.0, "unit": "mg/L", "label": "Residual free chlorine"},
}

# CPCB NAQI: (conc_lo, conc_hi, index_lo, index_hi)
_PM25 = [
    (0, 30, 0, 50),
    (31, 60, 51, 100),
    (61, 90, 101, 200),
    (91, 120, 201, 300),
    (121, 250, 301, 400),
    (251, 500, 401, 500),
]
_PM10 = [
    (0, 50, 0, 50),
    (51, 100, 51, 100),
    (101, 250, 101, 200),
    (251, 350, 201, 300),
    (351, 430, 301, 400),
    (431, 600, 401, 500),
]
AQI_CATEGORIES = [
    (50, "Good"),
    (100, "Satisfactory"),
    (200, "Moderate"),
    (300, "Poor"),
    (400, "Very poor"),
    (500, "Severe"),
]


def _sub_index(conc: float, table) -> int:
    c = max(0.0, conc)
    for lo, hi, ilo, ihi in table:
        if c <= hi + 0.999:  # CPCB tables use integer bands (0-30, 31-60, ...)
            c_in = min(max(c, lo), hi)
            return round(ilo + (ihi - ilo) * (c_in - lo) / (hi - lo))
    return 500


def aqi(pm25: float | None = None, pm10: float | None = None) -> int | None:
    """NAQI = max of the pollutant sub-indices that are available."""
    subs = []
    if pm25 is not None:
        subs.append(_sub_index(pm25, _PM25))
    if pm10 is not None:
        subs.append(_sub_index(pm10, _PM10))
    return max(subs) if subs else None


def aqi_category(index: int) -> str:
    for upper, name in AQI_CATEGORIES:
        if index <= upper:
            return name
    return "Severe"


def water_violations(ph: float | None, turbidity: float | None, chlorine: float | None) -> list[str]:
    out = []
    if ph is not None and not (WATER["ph"]["min"] <= ph <= WATER["ph"]["max"]):
        out.append(f"pH {ph:.2f} outside 6.5–8.5")
    if turbidity is not None and turbidity > WATER["turbidity_ntu"]["permissible"]:
        out.append(f"turbidity {turbidity:.1f} NTU above permissible 5 NTU")
    if chlorine is not None and chlorine < WATER["chlorine_mgl"]["min"]:
        out.append(f"residual chlorine {chlorine:.2f} mg/L below 0.2 mg/L")
    return out
