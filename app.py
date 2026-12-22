"""Telegram webhook for the shopping assistant."""

import hmac
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

PRODUCTS = {
    "ghee": ("A2 Desi Cow Cultured Ghee", "https://vaaradhifarms.com/products/a2-desi-cow-ghee"),
    "honey": ("Farm Fresh Raw Natural Honey", "https://vaaradhifarms.com/products/natural-honey"),
    "shampoo": ("Familio All in One Kids Shampoo & Conditioner", "https://familio.in/products/all-in-one-hair-shampoo-conditioner-for-babies-kids-teens"),
}
AAROGYA_HOST = "www.aarogyanutrimix.in"
STORE_NAMES = {
    "vaaradhifarms.com": "Vaaradhi Farms",
    "familio.in": "Familio",
    AAROGYA_HOST: "Aarogya Nutri Mix",
}
VARAADHI_PRODUCTS = ("ghee", "honey")
PRODUCT_WORD = "|".join(PRODUCTS)
BUY_ITEM = rf"(?:[1-9][0-9]?\s+)?(?:{PRODUCT_WORD})"
BUY_REQUEST = re.compile(
    rf"^/?(?:buy|order)\s+(both|{BUY_ITEM}(?:(?:\s+and\s+|,\s*){BUY_ITEM})*)[.!]?$",
    re.IGNORECASE,
)
AAROGYA_ORIGIN = f"https://{AAROGYA_HOST}"
MAX_UPDATE_BYTES = 256 * 1024
LOG = logging.getLogger(__name__)


def telegram(method, payload):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=8) as response:
        if not json.load(response).get("ok"):
            raise ValueError("Telegram rejected the request")


def webhook_secret():
    explicit_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if explicit_secret:
        return explicit_secret
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if token:
        return hmac.digest(token.encode(), b"shopping-assistant-webhook-v1", "sha256").hex()
    return ""


def available_variant(product_url):
    request = Request(product_url + ".js", headers={"Accept": "application/json"})
    with urlopen(request, timeout=3) as response:
        product = json.loads(response.read(262_144))
    variants = [
        variant for variant in product["variants"]
        if variant["available"] is True and type(variant["id"]) is int
        and variant["id"] > 0 and type(variant["price"]) is int
        and isinstance(variant["title"], str)
    ]
    return min(variants, key=lambda variant: variant["price"], default=None)


def checkout_signature(path):
    return hmac.digest(
        webhook_secret().encode(), f"checkout-address:{path}".encode(), "sha256"
    ).hex()


def checkout_button_url(host, items):
    cart = ",".join(items)
    origin = os.getenv("RENDER_EXTERNAL_URL")
    if origin and webhook_secret() and (os.getenv("CHECKOUT_SHIPPING_ADDRESS") or (host == "vaaradhifarms.com" and os.getenv("CHECKOUT_EMAIL"))):
        path = f"/checkout/{host}/{cart}/{int(time.time()) + 900}"
        return f"{origin.rstrip('/')}{path}/{checkout_signature(path)}"
    return f"https://{host}/cart/{cart}"


def checkout_destination(path):
    match = re.fullmatch(
        r"(/checkout/([a-z.]+)/([0-9]+:[0-9]+(?:,[0-9]+:[0-9]+)*)/([0-9]{1,12}))/([a-f0-9]{64})",
        path,
    )
    if not match or not webhook_secret():
        return None
    signed_path, host, cart, expiry, signature = match.groups()
    if host not in STORE_NAMES or not hmac.compare_digest(checkout_signature(signed_path), signature):
        return None
    if int(expiry) < time.time():
        return None
    destination = f"https://{host}/cart/{cart}"
    try:
        address = json.loads(os.getenv("CHECKOUT_SHIPPING_ADDRESS", "{}"))
    except ValueError:
        address = {}
    if not isinstance(address, dict):
        address = {}
    params = {
        f"checkout[shipping_address][{field}]": address[field]
        for field in ("first_name", "last_name", "address1", "address2", "city", "province", "zip", "country", "phone")
        if isinstance(address.get(field), str) and address[field]
    }
    if host == "vaaradhifarms.com":
        email = os.getenv("CHECKOUT_EMAIL", "").strip()
        if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            params["checkout[email]"] = email
    delivery_phone = params.get("checkout[shipping_address][phone]")
    if host == "familio.in" and delivery_phone:
        params["checkout[phone]"] = delivery_phone
    return f"{destination}?{urlencode(params)}" if params else destination


def checkout_reply(chat_id, request):
    quantities = {}
    if request.lower() == "both":
        quantities = dict.fromkeys(VARAADHI_PRODUCTS, 1)
    else:
        for quantity, key in re.findall(rf"(?:(\d+)\s+)?({PRODUCT_WORD})", request.lower()):
            quantities[key] = quantities.get(key, 0) + int(quantity or "1")

    carts = {}
    summary = []
    for key, quantity in quantities.items():
        name, url = PRODUCTS[key]
        try:
            variant = available_variant(url)
        except (URLError, TimeoutError, ValueError, KeyError, TypeError):
            variant = None
        if variant is None:
            return {
                "chat_id": chat_id,
                "text": f"I couldn’t confirm availability for {name}. Check the store before ordering.",
                "reply_markup": {"inline_keyboard": [[{"text": name, "url": url}]]},
            }
        host = urlsplit(url).netloc
        carts.setdefault(host, []).append(f"{variant['id']}:{quantity}")
        summary.append(f"{quantity} × {name} ({variant['title']})")

    checkout_buttons = [
        [{"text": f"Review and pay on {STORE_NAMES[host]}", "url": checkout_button_url(host, items)}]
        for host, items in carts.items()
    ]
    return {
        "chat_id": chat_id,
        "text": "\n".join(summary),
        "reply_markup": {"inline_keyboard": checkout_buttons},
    }


def aarogya_checkout_button(product, quantity):
    handle = product.get("handle")
    title = product.get("title")
    if not isinstance(handle, str) or not re.fullmatch(r"[a-z0-9-]+", handle):
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    try:
        variant = available_variant(f"{AAROGYA_ORIGIN}/products/{handle}")
    except (URLError, TimeoutError, ValueError, KeyError, TypeError):
        return None
    if variant is None:
        return None
    size = "" if variant["title"] == "Default Title" else f" · {variant['title']}"
    return {
        "text": f"{quantity} × {title}{size}",
        "url": checkout_button_url(AAROGYA_HOST, [f"{variant['id']}:{quantity}"]),
    }


def aarogya_catalog_reply(chat_id, page):
    browse_url = f"{AAROGYA_ORIGIN}/collections/all-products"
    buttons = []
    try:
        request = Request(
            f"{browse_url}/products.json?limit=6&page={page}",
            headers={"Accept": "application/json"},
        )
        with urlopen(request, timeout=3) as response:
            products = json.loads(response.read(524_288))["products"]
        for product in products:
            title = product["title"]
            handle = product["handle"]
            if not re.fullmatch(r"[a-z0-9-]+", handle):
                continue
            variants = [
                variant for variant in product["variants"]
                if variant["available"] is True and type(variant["id"]) is int and variant["id"] > 0
            ]
            if variants:
                variant = min(variants, key=lambda item: Decimal(item["price"]))
                size = "" if variant["title"] == "Default Title" else f" · {variant['title']}"
                button = {
                    "text": f"Buy 1 × {title}{size}",
                    "url": checkout_button_url(AAROGYA_HOST, [f"{variant['id']}:1"]),
                }
            else:
                button = {"text": f"View {title} (sold out)", "url": f"{AAROGYA_ORIGIN}/products/{handle}"}
            buttons.append([button])
        message = f"Aarogya catalog · Page {page}. Tap an available item to open checkout."
        if not products:
            message = f"No products on page {page}."
        if len(products) == 6:
            message += f"\nNext page: Aarogya all {page + 1}"
        if page > 1:
            message += f"\nPrevious page: Aarogya all {page - 1}"
    except (URLError, TimeoutError, ValueError, KeyError, TypeError, InvalidOperation):
        message = "The catalog could not load. You can open Aarogya’s full catalog below."

    return {
        "chat_id": chat_id,
        "text": message,
        "reply_markup": {"inline_keyboard": buttons + [[{"text": "View full catalog on Aarogya", "url": browse_url}]]},
    }


def aarogya_reply(chat_id, text):
    command = re.fullmatch(r"/?(?:buy\s+)?aarogya(?:(?:\s*:\s*|\s+)(.*))?", text, re.IGNORECASE)
    if not command:
        return None
    query = (command.group(1) or "").strip()
    catalog = re.fullmatch(r"all(?:\s+([1-9][0-9]{0,2}))?", query, re.IGNORECASE)
    if catalog or not query:
        return aarogya_catalog_reply(chat_id, int(catalog.group(1) or "1") if catalog else 1)
    quantity = 1
    amount = re.fullmatch(r"([1-9][0-9]?)\s+(.+)", query)
    if amount:
        quantity, query = int(amount.group(1)), amount.group(2)
    if not query or len(query) > 200:
        return {"chat_id": chat_id, "text": "Try “Aarogya all” to browse or “Aarogya: hair oil” to search."}

    params = {
        "q": query,
        "resources[type]": "product",
        "resources[limit]": 4,
        "resources[options][unavailable_products]": "hide",
    }
    search_url = f"{AAROGYA_ORIGIN}/search?{urlencode({'q': query, 'type': 'product'})}"
    try:
        request = Request(
            f"{AAROGYA_ORIGIN}/search/suggest.json?{urlencode(params)}",
            headers={"Accept": "application/json"},
        )
        with urlopen(request, timeout=3) as response:
            products = json.loads(response.read(262_144))["resources"]["results"]["products"]
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = workers.map(
                lambda product: aarogya_checkout_button(product, quantity),
                (product for product in products[:4] if isinstance(product, dict)),
            )
            buttons = [[button] for button in results if button is not None]
    except (URLError, TimeoutError, ValueError, KeyError, TypeError):
        buttons = []

    return {
        "chat_id": chat_id,
        "text": (
            "Select a product to open Aarogya checkout. Each option uses the lowest-priced available size."
            if buttons else "I couldn’t find an available checkout option. You can check Aarogya’s search results."
        ),
        "reply_markup": {
            "inline_keyboard": buttons + [[{"text": "Search on Aarogya", "url": search_url}]]
        },
    }


def amazon_reply(chat_id, text):
    command = re.fullmatch(r"/?amazon(?:\s*:\s*|\s+)(.*)", text, re.IGNORECASE)
    query = command.group(1).strip() if command else text
    if query.lower().startswith("https://"):
        try:
            url = urlsplit(query)
        except ValueError:
            return None
        if url.netloc.lower() not in {"amazon.in", "www.amazon.in"}:
            return None
        asin = re.search(r"/(?:dp|gp/product)/([a-z0-9]{10})(?:/|$)", url.path, re.IGNORECASE)
        if not asin:
            return {"chat_id": chat_id, "text": "Paste an Amazon.in product link or try “Amazon: kids shampoo”."}
        destination = f"https://www.amazon.in/dp/{asin.group(1).upper()}"
        label = "Open product on Amazon India"
    elif command and query and len(query) <= 250:
        destination = f"https://www.amazon.in/s?{urlencode({'k': query})}"
        label = "View Amazon India search results"
    elif command or text.lower() in {"amazon", "/amazon"}:
        return {"chat_id": chat_id, "text": "Try “Amazon: kids shampoo” or paste an Amazon.in product link."}
    else:
        return None

    return {
        "chat_id": chat_id,
        "text": "Choose your item and complete checkout on Amazon India.",
        "reply_markup": {"inline_keyboard": [[{"text": label, "url": destination}]]},
    }


PAYTM_FASTAG_URL = "https://paytm.com/fastag-recharge"


def fastag_balance_reply(chat_id):
    message = "In Paytm, tap Check now on the saved IDFC FIRST or HDFC FASTag."
    label = "Check balance in Paytm"
    return {
        "chat_id": chat_id,
        "text": message,
        "reply_markup": {"inline_keyboard": [[{"text": label, "url": PAYTM_FASTAG_URL}]]},
    }


FASTAG_AMOUNT = "500.00"
FASTAG_ISSUERS = {
    "idfc": ("IDFC FIRST Bank", "idfcnetc"),
    "hdfc": ("HDFC Bank", "hdfcbank"),
}


def fastag_vehicle(issuer):
    plate = os.getenv(f"FASTAG_{issuer.upper()}_VEHICLE", "").strip().upper()
    return plate if re.fullmatch(r"[A-Z0-9]{6,12}", plate) else None


def fastag_reply(chat_id):
    origin = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    buttons = []
    if origin and webhook_secret():
        expires = int(time.time()) + 900
        for issuer, (bank, _) in FASTAG_ISSUERS.items():
            plate = fastag_vehicle(issuer)
            if plate:
                path = f"/fastag/{issuer}/{expires}"
                buttons.append([{
                    "text": f"₹500 in PhonePe · {bank} · {plate[-4:]}",
                    "url": f"{origin}{path}/{checkout_signature(path)}",
                }])

    message = ("Choose a vehicle to open the ₹500 PhonePe recharge. Verify the recipient in PhonePe, then approve the payment."
               if buttons else "Open Paytm to recharge your FASTag.")
    buttons.append([{"text": "Open Paytm FASTag", "url": "https://paytm.com/fastag-recharge"}])
    return {"chat_id": chat_id, "text": message, "reply_markup": {"inline_keyboard": buttons}}


def fastag_payment_page(path):
    match = re.fullmatch(r"(/fastag/(idfc|hdfc)/([0-9]{1,12}))/([a-f0-9]{64})", path)
    if not match or not webhook_secret():
        return None
    signed_path, issuer, expires, signature = match.groups()
    if int(expires) < time.time() or not hmac.compare_digest(checkout_signature(signed_path), signature):
        return None
    plate = fastag_vehicle(issuer)
    if not plate:
        return None

    bank, handle = FASTAG_ISSUERS[issuer]
    vpa = f"netc.{plate}@{handle}"
    payment = "intent://pay?" + urlencode({
        "pa": vpa, "pn": bank, "am": FASTAG_AMOUNT, "cu": "INR", "tn": "FASTag recharge",
    }) + "#Intent;scheme=upi;package=com.phonepe.app;end"
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FASTag recharge</title>
<style>
body {{font: 1rem system-ui; max-width: 32rem; padding: 1.5rem; margin: 2vh auto;}}
a {{display: inline-block; padding: .8rem 1rem; background: #164aa8; color: white; border-radius: .5rem;}}
code {{overflow-wrap: anywhere;}}
</style>
<main>
<h1>₹500 FASTag recharge</h1>
<p>{escape(bank)} · Vehicle ending {escape(plate[-4:])}</p>
<p><a href="{escape(payment, quote=True)}">Open PhonePe</a></p>
<p>Verify the recipient and amount in your UPI app before approving.</p>
<p>If PhonePe does not open, use Pay by UPI ID in PhonePe and enter ₹500.</p>
<p><code>{escape(vpa)}</code></p>
</main></html>""".encode()


TGSPDCL_BILL_REVIEW = "https://www.billdesk.com/pgidsk/pgmerc/tsspdclpgi/TSSPDCLPGIConfirm.jsp"


def electricity_service(account):
    number = os.getenv(f"TGSPDCL_SERVICE_{account}", "").strip()
    return number if re.fullmatch(r"1[0-9]{8}", number) else None


def electricity_reply(chat_id):
    origin = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    buttons = []
    if origin and webhook_secret():
        expires = int(time.time()) + 900
        for account in ("1", "2"):
            number = electricity_service(account)
            if number:
                path = f"/electricity/{account}/{expires}"
                buttons.append([{
                    "text": f"Review bill · TGSPDCL · {number[-4:]}",
                    "url": f"{origin}{path}/{checkout_signature(path)}",
                }])
    if not buttons:
        return {"chat_id": chat_id, "text": "No TGSPDCL bill accounts are configured yet."}
    return {
        "chat_id": chat_id,
        "text": "Choose a saved TGSPDCL account to review its current bill.",
        "reply_markup": {"inline_keyboard": buttons},
    }


def electricity_bill_page(path):
    match = re.fullmatch(r"(/electricity/([12])/([0-9]{1,12}))/([a-f0-9]{64})", path)
    if not match or not webhook_secret():
        return None
    signed_path, account, expires, signature = match.groups()
    if int(expires) < time.time() or not hmac.compare_digest(checkout_signature(signed_path), signature):
        return None
    number = electricity_service(account)
    if not number:
        return None
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TGSPDCL bill review</title>
<style>
body {{font: 1rem system-ui; max-width: 32rem; padding: 1.5rem; margin: 2vh auto;}}
button {{font: inherit; color: white; background: #164aa8; border: 0; border-radius: .5rem; padding: .8rem 1rem;}}
</style>
<main>
<h1>TGSPDCL electricity bill</h1>
<p>Service number ending {number[-4:]}</p>
<form action="{TGSPDCL_BILL_REVIEW}" method="post">
<input type="hidden" name="uscno" value="{number}">
<input type="hidden" name="choice" value="on">
<input type="hidden" name="circle" value="">
<input type="hidden" name="ero" value="">
<input type="hidden" name="sno" value="">
<input type="hidden" name="preflag" value="N">
<input type="hidden" name="txtEmailID" value="NA">
<button type="submit">Review current bill on BillDesk</button>
</form>
</main></html>""".encode()


def reply(update, owner_id):
    if not isinstance(update, dict):
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    sender = message.get("from")
    text = message.get("text")
    if (
        not isinstance(chat, dict)
        or chat.get("type") != "private"
        or str(chat.get("id")) != owner_id
        or not isinstance(sender, dict)
        or str(sender.get("id")) != owner_id
        or not isinstance(text, str)
    ):
        return None

    text = text.strip()
    if re.fullmatch(r"/?(?:(?:check|pending|traffic)\s+)*challans?", text, re.IGNORECASE):
        buttons = []
        for issuer in FASTAG_ISSUERS:
            plate = fastag_vehicle(issuer)
            if plate:
                buttons.append([{
                    "text": f"Copy vehicle ending {plate[-4:]}",
                    "copy_text": {"text": plate},
                }])
        buttons.append([{
            "text": "Open Telangana Police eChallan",
            "url": "https://echallan.tspolice.gov.in/",
        }])
        return {
            "chat_id": chat["id"],
            "text": (
                "Open the official portal and enter the vehicle number. Complete its verification, "
                "then select all eligible pending challans for that vehicle if the portal offers it. "
                "Review the total before paying. Check each vehicle separately."
            ),
            "reply_markup": {"inline_keyboard": buttons},
        }

    if re.fullmatch(r"/?(?:pay\s+)?electricity(?:[_ ]bills?)?", text, re.IGNORECASE):
        return electricity_reply(chat["id"])

    if re.fullmatch(r"/?(?:get(?:\s+(?:fastag\s+)?balances?)?|(?:check\s+)?fastag\s+balances?)", text, re.IGNORECASE):
        return fastag_balance_reply(chat["id"])

    if re.fullmatch(r"/?(?:recharge\s+)?(?:fastag|fast[ -]?tag)(?:\s+recharge)?", text, re.IGNORECASE):
        return fastag_reply(chat["id"])

    aarogya = aarogya_reply(chat["id"], text)
    if aarogya is not None:
        return aarogya

    amazon = amazon_reply(chat["id"], text)
    if amazon is not None:
        return amazon

    purchase = BUY_REQUEST.fullmatch(text)
    if purchase:
        return checkout_reply(chat["id"], purchase.group(1))

    words = set(re.findall(r"[a-z]+", text.lower()))
    selected = [product for key, product in PRODUCTS.items() if key in words]
    if words.intersection({"shop", "products"}):
        selected = list(PRODUCTS.values())
    elif "both" in words:
        selected = [product for key, product in PRODUCTS.items() if key in VARAADHI_PRODUCTS or key in words]

    result = {"chat_id": chat["id"]}
    if selected:
        result["text"] = "Choose a product to select its size and quantity and check out on the store’s website."
        result["reply_markup"] = {
            "inline_keyboard": [[{"text": name, "url": url}] for name, url in selected]
        }
    else:
        result["text"] = 'Ask for ghee, honey, or shampoo. For checkout, try “buy shampoo” or “buy ghee and shampoo”. Try “Amazon: kids shampoo” or “Aarogya all” to browse the catalog.'
    return result


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Avoid retaining request paths or Telegram identifiers in logs.
        return

    def do_GET(self):
        if self.path == "/healthz":
            self.respond(200, b"ok\n")
        elif self.path.startswith(("/fastag/", "/electricity/")):
            page = (electricity_bill_page(self.path) if self.path.startswith("/electricity/")
                    else fastag_payment_page(self.path))
            if page is None:
                self.respond(404, b"Link expired or invalid. Ask the bot for a new link.")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif self.path.startswith("/checkout/"):
            destination = checkout_destination(self.path)
            if destination is None:
                self.respond(404, b"Checkout link expired or invalid. Ask the bot for a new link.")
                return
            self.send_response(302)
            self.send_header("Location", destination)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.respond(404)

    def do_POST(self):
        if self.path != "/telegram/webhook":
            self.respond(404)
            return
        expected = webhook_secret()
        owner_id = os.getenv("TELEGRAM_OWNER_ID", "")
        if not expected or not owner_id or not os.getenv("TELEGRAM_BOT_TOKEN"):
            self.respond(503)
            return
        supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            self.respond(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_UPDATE_BYTES:
                self.respond(400)
                return
            update = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError, TimeoutError):
            self.respond(400)
            return

        result = reply(update, owner_id)
        if result:
            try:
                telegram("sendMessage", result)
            except (URLError, ValueError, TimeoutError):
                LOG.warning("Telegram sendMessage failed")
                self.respond(502)
                return
        self.respond(200)

    def setup(self):
        super().setup()
        self.connection.settimeout(10)


def register_webhook(base_url):
    url = urlsplit(base_url)
    if url.scheme != "https" or not url.hostname or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Provide the HTTPS service origin")
    secret = webhook_secret()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
        raise ValueError("Invalid webhook secret format")
    telegram(
        "setWebhook",
        {
            "url": f"{base_url.rstrip('/')}/telegram/webhook",
            "secret_token": secret,
            "allowed_updates": ["message"],
        },
    )


def register_render_webhook(base_url, stopping):
    while not stopping.is_set():
        try:
            register_webhook(base_url)
        except ValueError:
            LOG.error("Invalid Telegram webhook configuration")
            return
        except (URLError, TimeoutError):
            LOG.warning("Telegram webhook registration failed. Retrying in 60 seconds.")
            stopping.wait(60)
        else:
            LOG.info("Telegram webhook registered.")
            return


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) == 3 and sys.argv[1] == "register-webhook":
        try:
            register_webhook(sys.argv[2])
        except (URLError, ValueError, TimeoutError, KeyError):
            sys.exit("Webhook registration failed. Check the service URL and Telegram settings.")
        print("Telegram webhook registered.")
    elif len(sys.argv) == 1:
        with ThreadingHTTPServer(("0.0.0.0", int(os.getenv("PORT", "8000"))), Handler) as server:
            origin = os.getenv("RENDER_EXTERNAL_URL")
            stopping = threading.Event()
            if origin and os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_OWNER_ID"):
                threading.Thread(target=register_render_webhook, args=(origin, stopping), daemon=True).start()
            try:
                server.serve_forever()
            finally:
                stopping.set()
    else:
        sys.exit("Usage: python app.py [register-webhook HTTPS_SERVICE_ORIGIN]")
