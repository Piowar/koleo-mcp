"""Adresy KOLEO i lista dozwolonych adresów. Bez sieci i bez przeglądarki."""
import re
from urllib.parse import urlsplit

BASE = "https://koleo.pl"
ACCOUNT = {
    "panel": "/my", "tickets": "/my/orders", "archive": "/my/orders/archive",
    "passengers": "/my/passengers", "new_passenger": "/my/passengers/new",
    "discounts": "/my/account", "finances": "/my/finances",
    "transactions": "/my/finances/transactions", "invoice": "/my/finances/invoice-details",
    "cards": "/my/finances/payment-cards", "gift_card": "/my/finances/gift-card",
    "topup_blik": "/my/finances/blik", "topup_transfer": "/my/finances/transfer",
    "notifications": "/my/settings", "yearly": "/my/yearly-summaries",
}
SEARCH_PATH = r"/rozklad-pkp/([a-z0-9-]+)/([a-z0-9-]+)/(\d{2}-\d{2}-\d{4})_([0-2]\d:[0-5]\d)"
STATION_PATH = r"/dworzec-pkp/([a-z0-9-]+)(?:/(odjazdy|przyjazdy|uslugi))?"
COURSE_PATH = r"/connection/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[1-9][0-9]{0,17})"
OPTIONS_PATH = r"/traveloptions/[0-9]{1,18}"
TICKET_PATH = r"/ticket/[0-9]{1,12}"


def allowed(url: str) -> bool:
    """Czy adres wolno otworzyć z poziomu MCP (tylko koleo.pl, bez zapytań poza filtrami wyszukiwania)."""
    if not url.isascii() or not url.startswith(BASE + "/") or re.search(r"[\s#%\\]", url):
        return False
    parsed = urlsplit(url)
    if parsed.netloc != "koleo.pl":
        return False
    if re.fullmatch(SEARCH_PATH, parsed.path):
        return re.fullmatch(r"(?:direct|brands=[A-Z0-9]{1,10}(?:&direct)?)?", parsed.query) is not None
    return not parsed.query and (parsed.path in {"/", "/login", "/dworce-pkp", *ACCOUNT.values()}
                                 or bool(re.fullmatch(STATION_PATH, parsed.path))
                                 or bool(re.fullmatch(COURSE_PATH, parsed.path))
                                 or bool(re.fullmatch(OPTIONS_PATH, parsed.path))
                                 or bool(re.fullmatch(TICKET_PATH, parsed.path)))


def on_koleo(url: str) -> bool:
    """Czy bieżący adres strony nadal należy do KOLEO (po kliknięciach w formularzu)."""
    p = urlsplit(url)
    return p.scheme == "https" and p.netloc == "koleo.pl"
