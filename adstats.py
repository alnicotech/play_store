"""Ad-momentum rules shared by the web app (app.py) and the Play Pulse sync (pulse_sync.py)."""

MOMENTUM_CODES = {
    "Doubling down": "DD", "Growing": "GR", "Steady": "ST",
    "Pulling back": "PB", "Old ads only": "OO", "No ads": "NA",
}


def momentum(ad_count, l7, l30, prev):
    if not ad_count:
        return "No ads"
    if prev is not None:
        change = ad_count - prev
        pct = (100 * change / prev) if prev else (100 if ad_count else 0)
        if (pct >= 50 and change >= 5) or (prev == 0 and ad_count >= 5):
            return "Doubling down"
        if pct >= 15 and change >= 2:
            return "Growing"
        if pct <= -30:
            return "Pulling back"
        return "Steady"
    if l7 >= 10 and l7 / ad_count >= 0.3:
        return "Doubling down"
    if l30 >= 5 and l30 / ad_count >= 0.5:
        return "Growing"
    if l30 == 0 and ad_count >= 5:
        return "Old ads only"
    return "Steady"


def code(label: str) -> str:
    return MOMENTUM_CODES.get(label, "ST")
