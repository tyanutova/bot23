"""Суммы в целых копейках. Округление только при показе."""


def rub(kopecks):
    """123456 → '1 234,56 ₽'."""
    if kopecks is None:
        return "—"
    sign = "−" if kopecks < 0 else ""
    value = abs(int(kopecks))
    r, k = divmod(value, 100)
    grouped = f"{r:,}".replace(",", " ")
    return f"{sign}{grouped},{k:02d} ₽"


def parse_positive_rubles(text):
    """Строка рублей ('100' или '100.50') → копейки. None, если не положительное число."""
    if text is None:
        return None
    raw = str(text).strip().replace(" ", "").replace(",", ".")
    if not raw:
        return None
    try:
        if "." in raw:
            whole, frac = raw.split(".", 1)
            if not whole.isdigit() or not frac.isdigit() or len(frac) > 2:
                return None
            frac = (frac + "00")[:2]
            kopecks = int(whole) * 100 + int(frac)
        else:
            if not raw.isdigit():
                return None
            kopecks = int(raw) * 100
    except ValueError:
        return None
    return kopecks if kopecks > 0 else None
