#!/usr/bin/env python3
"""
Checks each product's own page for its current price and stock (runs nightly after build_products.py).

Most shop pages carry a hidden, machine-readable block (schema.org "Product" / "Offer", the same data
Google Shopping reads). This reads price and availability from it, with fallbacks for other markup.

Safety rules, so a customer never sees a wrong price:
  * A product's price is only updated, and "priceChecked" set to today, when its page was read properly.
  * If a page can't be read (blocked, changed layout, network error), nothing about it is changed. Its
    "priceChecked" date then ages, and the app stops showing a price older than a few days
    ("See price on Wickes" instead). It never guesses.
  * Pages that say the product is out of stock set "inStock": false; the app still lists those, marked
    "Out of stock", as shoppers can still find them (and they often come back).
  * Only products that can't be found set "found": false, which the app hides: the page answers "not found"
    (404 / 410), or it won't load while other pages from the same shop do. If no page from a shop loads,
    the check itself is being blocked (Wickes blocks GitHub's servers), so nothing is hidden.
  * Products still unchecked after STALE_DAYS are written to check_report.md, which the workflow turns
    into a GitHub issue (you get an email), so a blocked shop gets noticed.

Usage:
  python check_prices.py                 # check every product in products.json
  python check_prices.py --html id=file  # test with a saved page
"""
import argparse
import datetime as dt
import gzip
import html as htmllib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRODUCTS = HERE.parent / "products.json"
REPORT = HERE.parent / "check_report.md"
STALE_DAYS = 2  # report products not checked for longer than this (the app hides prices after 3 days)
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")

OUT_OF_STOCK_TEXT = re.compile(
    r"currently out of stock|this product is no longer available", re.I)


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-GB,en;q=0.9",
        "Accept-Encoding": "gzip"})
    try:
        res = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return e.code, ""
        raise
    with res:
        data = res.read()
        if res.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return res.status, data.decode("utf-8", "replace")


def _walk(node):
    """Every dict inside a JSON-LD document (handles @graph and nested lists)."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _type_is(d, name):
    t = d.get("@type")
    return t == name or (isinstance(t, list) and name in t)


def _num(v):
    try:
        n = float(str(v).replace(",", "").replace("£", "").strip())
        return round(n, 2) if 0 < n < 100000 else None
    except ValueError:
        return None


def read_page(text):
    """Returns {"price": float|None, "inStock": bool|None} from a product page's HTML."""
    price, stock = None, None
    prices, stocks = set(), []
    # 1. JSON-LD Product / Offer
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', text, re.S | re.I):
        try:
            doc = json.loads(htmllib.unescape(block.strip()))
        except ValueError:
            continue
        for d in _walk(doc):
            if not (_type_is(d, "Product") or _type_is(d, "ProductGroup")):
                continue
            offers = d.get("offers")
            for o in (offers if isinstance(offers, list) else [offers] if offers else []):
                if not isinstance(o, dict):
                    continue
                cur = (o.get("priceCurrency") or "GBP").upper()
                if cur != "GBP":
                    continue
                if o.get("lowPrice") and o.get("highPrice") and _num(o["lowPrice"]) != _num(o["highPrice"]):
                    prices.add(-1.0)  # a price range (options at different prices): can't tell which
                p = _num(o.get("price") or o.get("lowPrice") or (o.get("priceSpecification") or {}).get("price"))
                if p is not None:
                    prices.add(p)
                av = str(o.get("availability") or "")
                if av:
                    stocks.append(not re.search(r"OutOfStock|SoldOut|Discontinued", av, re.I))
    # Pages with options (e.g. pine or oak) carry several prices: too risky to pick one, so treat as unreadable.
    if len(prices) == 1:
        price = prices.pop()
    elif len(prices) > 1:
        return {"price": None, "inStock": None}
    if stocks:
        stock = any(stocks)  # in stock if any option is
    # 2. Microdata / meta tags
    if price is None:
        m = (re.search(r'itemprop=["\']price["\'][^>]*content=["\']([\d.,]+)', text)
             or re.search(r'content=["\']([\d.,]+)["\'][^>]*itemprop=["\']price["\']', text)
             or re.search(r'property=["\'](?:product|og):price:amount["\'][^>]*content=["\']([\d.,]+)', text))
        if m:
            price = _num(m.group(1))
    if stock is None:
        m = re.search(r'itemprop=["\']availability["\'][^>]*(?:content|href)=["\']([^"\']+)', text)
        if m:
            stock = not re.search(r"OutOfStock|SoldOut|Discontinued", m.group(1), re.I)
    # Merchants often mark up the ex-VAT price but show the inc-VAT one to the public (e.g. "£10.79 inc VAT"
    # beside 8.99). Use the inc-VAT figure when it's on the page and matches price + 20% VAT.
    if price is not None:
        plain = re.sub(r"<[^>]+>", " ", text)
        for m in re.finditer(r"£\s*([\d,]+\.\d{2})\s*(?:inc\.?|incl\.?|including)\s*VAT", plain, re.I):
            inc = _num(m.group(1))
            if inc is not None and abs(inc - round(price * 1.2, 2)) <= 0.02:
                price = inc
                break
    # 3. Plain "out of stock" wording on the page beats a missing or stale markup flag.
    # (Scripts and styles are removed first: shop code often contains these words for every product.)
    visible = re.sub(r"<(script|style|template|noscript)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    if OUT_OF_STOCK_TEXT.search(re.sub(r"<[^>]+>", " ", visible)):
        stock = False
    return {"price": price, "inStock": stock}


class LoadError(Exception):
    """The page didn't load at all (timeout, refused, blocked, server error)."""


def check(products, pages=None, today=None):
    today = today or dt.date.today()
    ok, failed = 0, []
    loaded = {}      # shop -> True once any of its pages has loaded
    no_load = []     # products whose page didn't load
    for p in products:
        shop = p.get("retailer", "")
        try:
            if pages is not None:
                if p["id"] not in pages:
                    continue
                status, text = 200, Path(pages[p["id"]]).read_text()
            else:
                try:
                    status, text = fetch(p["url"])
                except Exception as exc:
                    raise LoadError(f"page didn't load: {exc}") from exc
                finally:
                    time.sleep(2)  # be gentle with the shops
            loaded[shop] = True
            if status in (404, 410):
                p["found"] = False  # the shop says the page doesn't exist: hide it
                failed.append(p)
                print(f"GONE {p['id']}: page not found ({status}), hidden", file=sys.stderr)
                continue
            p["found"] = True
            got = read_page(text)
            if got["price"] is None:
                raise RuntimeError("no price found on the page")
            p["price"] = got["price"]
            if got["inStock"] is not None:
                p["inStock"] = got["inStock"]
            p["priceChecked"] = today.isoformat()
            ok += 1
            print(f"ok   {p['id']}: £{got['price']:.2f} {'in stock' if p.get('inStock', True) else 'OUT OF STOCK'}")
        except LoadError as exc:
            no_load.append(p)
            failed.append(p)
            print(f"FAIL {p['id']}: {exc}", file=sys.stderr)
        except Exception as exc:  # loaded but couldn't be read: leave it exactly as it was
            failed.append(p)
            print(f"FAIL {p['id']}: {exc}", file=sys.stderr)
    # A page that won't load while the same shop's other pages do has gone; if none of a shop's pages loaded,
    # it's the check that's blocked, so those products stay as they were.
    for p in no_load:
        if loaded.get(p.get("retailer", "")):
            p["found"] = False
            print(f"GONE {p['id']}: won't load though other pages from the shop do, hidden", file=sys.stderr)
    return ok, failed


def stale(products, today=None):
    today = today or dt.date.today()
    out = []
    for p in products:
        c = p.get("priceChecked")
        age = (today - dt.date.fromisoformat(c)).days if c else None
        if age is None or age > STALE_DAYS:
            out.append((p, age))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--products", default=str(PRODUCTS))
    ap.add_argument("--html", action="append", default=[], help="id=path.html to test with a saved page")
    args = ap.parse_args()
    path = Path(args.products)
    catalogue = json.loads(path.read_text())
    pages = dict(h.split("=", 1) for h in args.html) or None
    ok, failed = check(catalogue["products"], pages)
    if ok:
        catalogue["updated"] = dt.date.today().isoformat()
    path.write_text(json.dumps(catalogue, indent=2, ensure_ascii=False) + "\n")
    print(f"Checked {ok}, could not check {len(failed)}")

    old = stale(catalogue["products"])
    if old:
        lines = ["These products' prices couldn't be checked automatically. The app is **hiding their prices** "
                 "(it shows \"See price on the shop\") until they're checked again.", "",
                 "| Product | Shop | Last checked |", "|---|---|---|"]
        for p, age in old:
            gone = " (hidden: page not found)" if p.get("found") is False else ""
            lines.append(f"| [{p['name']}]({p['url']}){gone} | {p['retailer']} | "
                         f"{p.get('priceChecked') or 'never'}{f' ({age} days ago)' if age is not None else ''} |")
        lines += ["", "To fix by hand: open the page, then edit `price`, `inStock` and `priceChecked` (today's "
                  "date) for that product in products.json."]
        REPORT.write_text("\n".join(lines) + "\n")
    elif REPORT.exists():
        REPORT.unlink()


if __name__ == "__main__":
    main()
