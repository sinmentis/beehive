"""First 'monitor' Channel Source: watches one collection page of any storefront running on
Shopify (confirmed against arcteryx.co.nz, bivouac.co.nz, and furtherfaster.co.nz -- three NZ
outdoor retailers whose "outlet"/"sale" collections are plain, unauthenticated Shopify storefronts).
Shopify exposes every collection's contents as JSON for free at
<collection_url>/products.json -- no scraping, no headless browser, no API key.

Unlike editorial connectors (each fetched item is either new-to-us or already-seen), a price
monitor's interesting signal IS a state change on an already-seen product. external_id is the
product's stable Shopify id, so the same listing keeps one Item row across cycles; its current
price/availability live in raw_metadata and are refreshed in place by the mutable-snapshot
persistence path (db/items.py's upsert_mutable_item), which is also where a price move or a
return to stock is turned into a deliverable event. This connector's only job is
fetch-and-normalize -- it does not itself decide what changed. The lowest variant price that is
in stock, that variant's own reference price, and whether any variant is available are captured for
that downstream comparison, along with a best-effort image_url for presentation.

Optional config key 'vendors': a list of brand names to keep, matched case-insensitively
against each product's 'vendor' field. This filtering happens locally, AFTER fetching every
page of the collection: Shopify's public products.json feed has no server-side vendor/
product_type/tag filter of its own (confirmed empirically -- storefront filter-widget query
params and #fragments the shopper's browser understands are silently ignored by this endpoint,
which only recognises 'limit'/'page'), so there is no URL to build that would filter upstream.

Tests inject a fake fetch_json and never touch the network."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from beehive.connectors.base import RawItem
from beehive.connectors.http import fetch_json
from beehive.connectors.paging import Page, collect_pages
from beehive.connectors.registry import register
from beehive.domain.channels import ChannelKind

_USER_AGENT = "beehive/0.1 (personal information hub)"
_REQUEST_TIMEOUT_SECONDS = 20
_REQUEST_ATTEMPTS = 3
_PAGE_SIZE = 250
# Bounds one cycle at 5,000 products (about 50 MB parsed) rather than trusting an unbounded
# storefront to stay small. A clearance collection can still outgrow a small cap: bivouac.co.nz
# passed 1,000 products in September 2026.
_MAX_PAGES = 20

JsonFetcher = Callable[[str], Any]


def _default_fetch_json(url: str) -> Any:
    return fetch_json(
        url,
        user_agent=_USER_AGENT,
        timeout=_REQUEST_TIMEOUT_SECONDS,
        max_attempts=_REQUEST_ATTEMPTS,
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _variant_summary(variants: list) -> dict[str, Any]:
    """The price a shopper can get today: the cheapest variant that is in stock, or the cheapest of
    all once everything is sold out. The reference price belongs to that same variant, because
    pairing one size's price with another's would show a discount nobody can buy."""
    candidates: list[tuple[float, float | None, bool]] = []
    for variant in variants if isinstance(variants, list) else []:
        if not isinstance(variant, dict):
            continue
        try:
            price = float(variant["price"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            compare_price = float(variant.get("compare_at_price") or 0)
        except (TypeError, ValueError):
            compare_price = 0.0
        candidates.append((
            price,
            compare_price if compare_price > price else None,
            bool(variant.get("available")),
        ))
    if not candidates:
        raise ValueError("product has no variant with a usable price")
    # Among equally cheap variants, the one with the highest reference price.
    price, compare_at_price, available = min(
        candidates, key=lambda variant: (not variant[2], variant[0], -(variant[1] or 0.0)))
    return {
        "price": price,
        "compare_at_price": compare_at_price,
        "on_sale": compare_at_price is not None,
        "available": available,
    }


def _image_url_from_candidate(value: Any) -> str | None:
    """A usable image URL from one Shopify image shape, or None. Shopify returns images either as
    objects carrying a 'src' URL or, in some feeds, as a bare URL string; anything else yields
    None rather than a guessed URL."""
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        src = value.get("src")
        if isinstance(src, str) and src.strip():
            return src.strip()
    return None


def _extract_image_url(product: dict) -> str | None:
    images = product.get("images")
    if isinstance(images, list):
        for image in images:
            url = _image_url_from_candidate(image)
            if url:
                return url
    for key in ("image", "featured_image"):
        url = _image_url_from_candidate(product.get(key))
        if url:
            return url
    return None


def _product_key(product: object) -> object:
    """A product's Shopify id, or the entry's own identity when it has none, so a malformed entry
    is never mistaken for a repeat and still reaches _to_raw_item's validation."""
    if isinstance(product, dict) and product.get("id") is not None:
        return str(product["id"])
    return id(product)


def _to_raw_item(product: dict, store_origin: str) -> RawItem:
    if not isinstance(product, dict):
        raise ValueError("product entry must be an object")
    product_id = product.get("id")
    handle = product.get("handle")
    title = product.get("title")
    if product_id is None or not handle or not title:
        raise ValueError("product needs an 'id', 'handle', and 'title'")
    summary = _variant_summary(product.get("variants"))
    tags = product.get("tags")
    return RawItem(
        external_id=str(product_id),
        title=title,
        url=f"{store_origin}/products/{handle}",
        body="",
        created_at=_parse_timestamp(product.get("published_at") or product.get("created_at")),
        raw_metadata={
            "price": summary["price"],
            "compare_at_price": summary["compare_at_price"],
            "on_sale": summary["on_sale"],
            "available": summary["available"],
            "vendor": product.get("vendor"),
            "product_type": product.get("product_type"),
            "tags": tags if isinstance(tags, list) else [],
            "image_url": _extract_image_url(product),
        },
    )


class ShopifyCollectionConnector:
    type_key = "shopify_collection"
    supported_channel_kinds = frozenset({ChannelKind.MONITOR})

    def __init__(self, fetch_json: JsonFetcher = _default_fetch_json):
        self._fetch_json = fetch_json

    def validate_config(self, config: dict) -> None:
        url = config.get("collection_url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("shopify_collection config needs a non-empty 'collection_url' key")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "shopify_collection config needs 'collection_url' to be a valid http(s) URL"
            )
        vendors = config.get("vendors")
        if vendors is not None and (
            not isinstance(vendors, list)
            or not all(isinstance(vendor, str) and vendor.strip() for vendor in vendors)
        ):
            raise ValueError(
                "shopify_collection config's 'vendors', if present, must be a list of "
                "non-empty brand name strings"
            )

    def fetch(self, config: dict) -> list[RawItem]:
        self.validate_config(config)
        # Parse rather than string-concatenate: collection_url may carry a storefront filter
        # widget's query string or #fragment (copied from the browser's address bar the same way
        # a land_sea_collection filtered URL is), and naively appending "/products.json?..." to
        # the raw string would fold that suffix into the existing query/fragment instead of
        # reaching the JSON endpoint. Any such filter params are dropped here rather than merged
        # in: Shopify's /products.json feed is a fixed, unfiltered dump of the collection that
        # ignores app-injected filter params regardless, so keeping them would be a no-op at best.
        parsed = urlparse(config["collection_url"].rstrip("/"))
        store_origin = f"{parsed.scheme}://{parsed.netloc}"

        def fetch_page(number: int) -> Page[dict]:
            params = urlencode({"limit": _PAGE_SIZE, "page": number})
            payload = self._fetch_json(f"{store_origin}{parsed.path}/products.json?{params}")
            if not isinstance(payload, dict) or not isinstance(payload.get("products"), list):
                raise ValueError("Shopify collection response needs a 'products' list")
            page_products = payload["products"]
            # products.json has no total or next link: only a short page marks the last one.
            return Page(items=page_products, has_more=len(page_products) >= _PAGE_SIZE)

        products = collect_pages(
            fetch_page, max_pages=_MAX_PAGES, label="Shopify collection", key=_product_key
        )

        # Applied once, after every page is in hand, so pagination above still sees the true,
        # unfiltered page sizes -- filtering per-page would make a partial last page look short
        # for the wrong reason and could stop pagination early.
        vendors = config.get("vendors")
        if vendors:
            allowed = {vendor.strip().casefold() for vendor in vendors}
            products = [
                product
                for product in products
                if isinstance(product, dict)
                and str(product.get("vendor") or "").strip().casefold() in allowed
            ]

        items = []
        for index, product in enumerate(products):
            try:
                items.append(_to_raw_item(product, store_origin))
            except Exception as exc:
                print(f"[shopify_collection] skipping product index={index}: {exc}")
        if products and not items:
            raise RuntimeError("Shopify collection returned no usable products")
        return items


register(ShopifyCollectionConnector())
