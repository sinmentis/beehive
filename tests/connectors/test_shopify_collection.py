from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from beehive.connectors.base import TruncatedSnapshotError
from beehive.connectors.http import ConnectorHttpError, ConnectorHttpErrorKind
from tests.connectors.http_stubs import urlopen_response as _urlopen_response
from beehive.connectors.shopify_collection import (
    _MAX_PAGES,
    ShopifyCollectionConnector,
    _default_fetch_json,
)

_COLLECTION_URL = "https://example-store.com/collections/outlet"


def _variant(price="49.99", compare_at_price=None, available=True):
    variant = {"price": price, "available": available}
    if compare_at_price is not None:
        variant["compare_at_price"] = compare_at_price
    return variant


def _product(
    product_id=1001,
    *,
    handle="alpha-jacket",
    title="Alpha Jacket",
    variants=None,
    vendor="Acme Outdoor",
    product_type="Jacket",
    tags=None,
    published_at="2026-05-05T11:12:16+10:00",
    created_at="2026-01-01T00:00:00+00:00",
    images=None,
):
    product = {
        "id": product_id,
        "handle": handle,
        "title": title,
        "variants": variants if variants is not None else [_variant()],
        "vendor": vendor,
        "product_type": product_type,
        "tags": tags if tags is not None else ["clearance"],
        "published_at": published_at,
        "created_at": created_at,
    }
    if images is not None:
        product["images"] = images
    else:
        product["images"] = [{"src": "https://cdn.example-store.com/alpha-1.jpg"}]
    return product


def _page(products):
    return {"products": products}


def test_type_key():
    assert ShopifyCollectionConnector().type_key == "shopify_collection"


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"collection_url": ""},
        {"collection_url": "   "},
        {"collection_url": 123},
        {"collection_url": "not-a-url"},
        {"collection_url": "ftp://example.com/collections/outlet"},
        {"collection_url": "https:///collections/outlet"},
        {"collection_url": "/relative/path"},
    ],
)
def test_validate_config_rejects_bad_urls(config):
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([]))
    with pytest.raises(ValueError):
        connector.validate_config(config)


def test_validate_config_accepts_a_valid_http_s_url():
    ShopifyCollectionConnector(fetch_json=lambda url: _page([])).validate_config(
        {"collection_url": _COLLECTION_URL}
    )


@pytest.mark.parametrize(
    "vendors",
    [
        "Arc'teryx",
        123,
        [""],
        ["  "],
        [123],
        ["Arc'teryx", ""],
    ],
)
def test_validate_config_rejects_a_malformed_vendors_list(vendors):
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([]))
    with pytest.raises(ValueError):
        connector.validate_config({"collection_url": _COLLECTION_URL, "vendors": vendors})


def test_validate_config_accepts_a_missing_or_valid_vendors_list():
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([]))
    connector.validate_config({"collection_url": _COLLECTION_URL})
    connector.validate_config({"collection_url": _COLLECTION_URL, "vendors": ["Arc'teryx"]})


def test_fetch_maps_product_fields_and_metadata():
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([_product()]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]

    assert item.external_id == "1001"
    assert item.title == "Alpha Jacket"
    assert item.url == "https://example-store.com/products/alpha-jacket"
    assert item.body == ""
    assert item.created_at == datetime.fromisoformat("2026-05-05T11:12:16+10:00")
    assert item.raw_metadata == {
        "price": 49.99,
        "compare_at_price": None,
        "on_sale": False,
        "available": True,
        "vendor": "Acme Outdoor",
        "product_type": "Jacket",
        "tags": ["clearance"],
        "image_url": "https://cdn.example-store.com/alpha-1.jpg",
    }


def test_fetch_uses_the_stable_product_id_regardless_of_price():
    # external_id must not encode price any more: a price move keeps the same stable id so the
    # mutable-snapshot path refreshes one row instead of accreting a new one per price.
    cheap = _product(variants=[_variant(price="10.00")])
    dear = _product(variants=[_variant(price="99.00")])
    cheap_item = ShopifyCollectionConnector(fetch_json=lambda url: _page([cheap])).fetch(
        {"collection_url": _COLLECTION_URL}
    )[0]
    dear_item = ShopifyCollectionConnector(fetch_json=lambda url: _page([dear])).fetch(
        {"collection_url": _COLLECTION_URL}
    )[0]
    assert cheap_item.external_id == "1001"
    assert dear_item.external_id == "1001"


def test_fetch_extracts_image_url_from_the_first_images_entry():
    product = _product(
        images=[
            {"src": "https://cdn.example-store.com/first.jpg"},
            {"src": "https://cdn.example-store.com/second.jpg"},
        ]
    )
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.raw_metadata["image_url"] == "https://cdn.example-store.com/first.jpg"


def test_fetch_extracts_image_url_from_a_single_image_object_or_string():
    without_images = _product(images=[])
    with_object = dict(without_images)
    with_object["image"] = {"src": "https://cdn.example-store.com/featured.jpg"}
    with_string = dict(without_images)
    with_string["image"] = "https://cdn.example-store.com/bare.jpg"

    object_item = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([with_object])
    ).fetch({"collection_url": _COLLECTION_URL})[0]
    string_item = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([with_string])
    ).fetch({"collection_url": _COLLECTION_URL})[0]

    assert object_item.raw_metadata["image_url"] == "https://cdn.example-store.com/featured.jpg"
    assert string_item.raw_metadata["image_url"] == "https://cdn.example-store.com/bare.jpg"


def test_fetch_leaves_image_url_none_when_no_usable_image_is_present():
    product = _product(images=[{"alt": "no src here"}, "   "])
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.raw_metadata["image_url"] is None


def test_fetch_falls_back_to_created_at_when_published_at_is_missing():
    product = _product(published_at=None)
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.created_at == datetime.fromisoformat("2026-01-01T00:00:00+00:00")


def test_fetch_leaves_created_at_none_when_no_usable_timestamp():
    product = _product(published_at=None, created_at=None)
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.created_at is None


@pytest.mark.parametrize(
    "variants, expected",
    [
        # Mirrors real bivouac.co.nz data: sizes and colours of one product on different discounts.
        (
            [
                _variant(price="30.00", compare_at_price="50.00"),
                _variant(price="20.00", compare_at_price="25.00"),
                _variant(price="45.00"),
            ],
            (20.0, 25.0, True, True),
        ),
        # The cheap size is not reduced, so it must not borrow the other size's reference price.
        (
            [_variant(price="20.00"), _variant(price="90.00", compare_at_price="100.00")],
            (20.0, None, False, True),
        ),
        # A sold-out size is not a price anyone can pay.
        (
            [
                _variant(price="10.00", compare_at_price="100.00", available=False),
                _variant(price="90.00", compare_at_price="100.00"),
            ],
            (90.0, 100.0, True, True),
        ),
        # With nothing in stock the cheapest variant still describes the listing.
        (
            [
                _variant(price="60.00", compare_at_price="80.00", available=False),
                _variant(price="50.00", compare_at_price="80.00", available=False),
            ],
            (50.0, 80.0, True, False),
        ),
        # Equally cheap variants: the one with the highest reference price.
        (
            [
                _variant(price="50.00"),
                _variant(price="50.00", compare_at_price="80.00"),
                _variant(price="50.00", compare_at_price="70.00"),
            ],
            (50.0, 80.0, True, True),
        ),
    ],
    ids=["mixed-discounts", "unreduced-cheapest", "sold-out-cheapest", "all-sold-out", "tie"],
)
def test_fetch_takes_price_and_reference_price_from_the_cheapest_variant_in_stock(
    variants, expected
):
    connector = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([_product(variants=variants)])
    )
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]

    metadata = item.raw_metadata
    assert (
        metadata["price"],
        metadata["compare_at_price"],
        metadata["on_sale"],
        metadata["available"],
    ) == expected


def test_fetch_ignores_compare_at_price_that_does_not_exceed_price():
    product = _product(variants=[_variant(price="30.00", compare_at_price="30.00")])
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.raw_metadata["on_sale"] is False
    assert item.raw_metadata["compare_at_price"] is None


def test_fetch_available_true_when_any_variant_is_available():
    variants = [
        _variant(price="10.00", available=False),
        _variant(price="12.00", available=True),
    ]
    product = _product(variants=variants)
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.raw_metadata["available"] is True


def test_fetch_tags_default_to_empty_list_when_not_a_list():
    product = _product()
    product["tags"] = "clearance, jackets"  # Shopify sometimes returns a bare string
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([product]))
    item = connector.fetch({"collection_url": _COLLECTION_URL})[0]
    assert item.raw_metadata["tags"] == []


def test_fetch_skips_a_product_with_no_usable_variant_price_and_keeps_the_rest(capsys):
    bad_product = _product(product_id=1, variants=[{"price": "not-a-number"}])
    good_product = _product(product_id=2, handle="beta-jacket", title="Beta Jacket")
    connector = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([bad_product, good_product])
    )
    items = connector.fetch({"collection_url": _COLLECTION_URL})

    assert [item.external_id for item in items] == ["2"]
    assert "skipping product index=0" in capsys.readouterr().out


def test_fetch_skips_a_product_with_no_variants_field_at_all(capsys):
    bad_product = _product(product_id=1)
    del bad_product["variants"]
    good_product = _product(product_id=2, handle="beta-jacket", title="Beta Jacket")
    connector = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([bad_product, good_product])
    )
    items = connector.fetch({"collection_url": _COLLECTION_URL})

    assert [item.external_id for item in items] == ["2"]
    assert "skipping product index=0" in capsys.readouterr().out


def test_fetch_skips_a_product_missing_id_handle_or_title(capsys):
    bad_product = _product(product_id=1)
    del bad_product["handle"]
    good_product = _product(product_id=2, handle="beta-jacket", title="Beta Jacket")
    connector = ShopifyCollectionConnector(
        fetch_json=lambda url: _page([bad_product, good_product])
    )
    items = connector.fetch({"collection_url": _COLLECTION_URL})

    assert [item.external_id for item in items] == ["2"]
    assert "skipping product index=0" in capsys.readouterr().out


def test_fetch_skips_a_non_dict_product_entry(capsys):
    connector = ShopifyCollectionConnector(
        fetch_json=lambda url: _page(["not-a-product", _product()])
    )
    items = connector.fetch({"collection_url": _COLLECTION_URL})
    assert [item.external_id for item in items] == ["1001"]
    assert "skipping product index=0" in capsys.readouterr().out


def test_fetch_raises_when_every_product_in_a_nonempty_payload_is_unusable():
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page([{"id": 1}]))
    with pytest.raises(RuntimeError, match="no usable products"):
        connector.fetch({"collection_url": _COLLECTION_URL})


@pytest.mark.parametrize(
    "payload", [None, [], {}, {"products": None}, {"products": "not-a-list"}]
)
def test_fetch_rejects_a_malformed_response_envelope(payload):
    connector = ShopifyCollectionConnector(fetch_json=lambda url: payload)
    with pytest.raises(ValueError, match="products"):
        connector.fetch({"collection_url": _COLLECTION_URL})


def test_fetch_requests_the_products_json_endpoint_with_pagination_params():
    calls = []

    def fetch_json(url):
        calls.append(url)
        return _page([])

    ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL}
    )

    assert len(calls) == 1
    parsed = urlparse(calls[0])
    assert parsed.path == "/collections/outlet/products.json"
    assert parse_qs(parsed.query) == {"limit": ["250"], "page": ["1"]}


def test_fetch_strips_a_trailing_slash_from_the_collection_url():
    calls = []

    def fetch_json(url):
        calls.append(url)
        return _page([])

    ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL + "/"}
    )
    assert calls[0].startswith(_COLLECTION_URL + "/products.json")


def test_fetch_reaches_the_products_json_endpoint_when_collection_url_has_a_hash_fragment():
    # A storefront filter widget's "#/filter:vendor:X" fragment copied from the browser bar must
    # not get folded into the requested path/query -- it needs to still land on /products.json.
    calls = []

    def fetch_json(url):
        calls.append(url)
        return _page([])

    ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL + "#/filter:vendor:Arcteryx/sort:price-ascending"}
    )

    assert len(calls) == 1
    parsed = urlparse(calls[0])
    assert parsed.path == "/collections/outlet/products.json"
    assert parse_qs(parsed.query) == {"limit": ["250"], "page": ["1"]}


def test_fetch_reaches_the_products_json_endpoint_when_collection_url_has_a_query_string():
    # A storefront filter widget's own "?pf_v_brand=X" query string must not get appended onto,
    # rather than merged into, the requested path -- it needs to still land on /products.json.
    calls = []

    def fetch_json(url):
        calls.append(url)
        return _page([])

    ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL + "?pf_v_brand=Arcteryx&sort=created-descending"}
    )

    assert len(calls) == 1
    parsed = urlparse(calls[0])
    assert parsed.path == "/collections/outlet/products.json"
    assert parse_qs(parsed.query) == {"limit": ["250"], "page": ["1"]}


def test_fetch_keeps_only_products_whose_vendor_is_in_the_configured_list():
    products = [
        _product(product_id=1, handle="a", vendor="Arc'teryx"),
        _product(product_id=2, handle="b", vendor="Patagonia"),
        _product(product_id=3, handle="c", vendor="Generic Brand"),
    ]
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page(products))

    items = connector.fetch(
        {"collection_url": _COLLECTION_URL, "vendors": ["Arc'teryx", "Patagonia"]}
    )

    assert {item.raw_metadata["vendor"] for item in items} == {"Arc'teryx", "Patagonia"}


def test_fetch_matches_configured_vendors_case_insensitively_and_trims_whitespace():
    products = [_product(product_id=1, handle="a", vendor="Arc'teryx")]
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page(products))

    items = connector.fetch(
        {"collection_url": _COLLECTION_URL, "vendors": ["  ARC\'TERYX  "]}
    )

    assert len(items) == 1


def test_fetch_returns_no_items_when_no_product_matches_the_configured_vendors():
    products = [_product(product_id=1, handle="a", vendor="Generic Brand")]
    connector = ShopifyCollectionConnector(fetch_json=lambda url: _page(products))

    items = connector.fetch({"collection_url": _COLLECTION_URL, "vendors": ["Arc'teryx"]})

    assert items == []


def test_fetch_does_not_filter_when_vendors_is_absent_or_empty():
    products = [_product(product_id=1, handle="a", vendor="Generic Brand")]

    for config in (
        {"collection_url": _COLLECTION_URL},
        {"collection_url": _COLLECTION_URL, "vendors": []},
    ):
        connector = ShopifyCollectionConnector(fetch_json=lambda url: _page(products))
        items = connector.fetch(config)
        assert len(items) == 1


def test_fetch_pages_until_a_short_page_signals_the_last_page():
    full_page = [_product(product_id=i) for i in range(250)]
    short_page = [_product(product_id=1000)]
    pages = {1: full_page, 2: short_page}
    calls = []

    def fetch_json(url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        calls.append(page)
        return _page(pages.get(page, []))

    items = ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL}
    )
    assert calls == [1, 2]
    assert len(items) == 251


def test_fetch_still_pages_by_the_true_page_size_when_a_vendor_filter_would_shrink_a_page():
    # A vendor filter must be applied only after every page is collected -- applying it per-page
    # could make an early, full page look short once filtered and stop pagination too soon.
    full_page = [
        _product(product_id=i, vendor="Arc'teryx" if i == 0 else "Other")
        for i in range(250)
    ]
    short_page = [_product(product_id=1000, vendor="Arc'teryx")]
    pages = {1: full_page, 2: short_page}
    calls = []

    def fetch_json(url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        calls.append(page)
        return _page(pages.get(page, []))

    items = ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL, "vendors": ["Arc'teryx"]}
    )
    assert calls == [1, 2]
    assert len(items) == 2


def test_fetch_stops_at_an_empty_page_without_requesting_further_pages():
    full_page = [_product(product_id=i) for i in range(250)]
    pages = {1: full_page, 2: []}
    calls = []

    def fetch_json(url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        calls.append(page)
        return _page(pages.get(page, []))

    items = ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL}
    )
    assert calls == [1, 2]
    assert len(items) == 250


def test_fetch_follows_a_collection_past_one_thousand_products():
    # The live bivouac.co.nz clearance shape: four full pages plus a short fifth page. A four-page
    # cap silently dropped the fifth page, and snapshot ingest then retired those listings.
    pages = {
        page: [_product(product_id=page * 1000 + i) for i in range(250)] for page in range(1, 5)
    }
    pages[5] = [_product(product_id=5000 + i) for i in range(5)]
    calls = []

    def fetch_json(url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        calls.append(page)
        return _page(pages.get(page, []))

    items = ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL}
    )
    assert calls == [1, 2, 3, 4, 5]
    assert len(items) == 1005


def test_fetch_accepts_a_collection_that_exactly_fills_the_page_cap():
    calls = []

    def fetch_json(url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        calls.append(page)
        if page > _MAX_PAGES:
            return _page([])
        return _page([_product(product_id=page * 1000 + i) for i in range(250)])

    items = ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
        {"collection_url": _COLLECTION_URL}
    )
    assert calls == list(range(1, _MAX_PAGES + 2))
    assert len(items) == _MAX_PAGES * 250


def test_fetch_raises_instead_of_returning_a_partial_snapshot_past_the_page_cap():
    calls = []

    def fetch_json(url):
        calls.append(url)
        page = int(parse_qs(urlparse(url).query)["page"][0])
        # Every page comes back "full" (250 items): an unbounded storefront could otherwise
        # make this paginate forever.
        return _page([_product(product_id=page * 1000 + i) for i in range(250)])

    with pytest.raises(TruncatedSnapshotError, match=f"exceeded the {_MAX_PAGES}-page cap"):
        ShopifyCollectionConnector(fetch_json=fetch_json).fetch(
            {"collection_url": _COLLECTION_URL}
        )
    assert len(calls) == _MAX_PAGES + 1


def test_default_json_fetch_uses_user_agent_and_timeout():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = _urlopen_response(b'{"products": []}')
        payload = _default_fetch_json(f"{_COLLECTION_URL}/products.json")

    request = urlopen.call_args.args[0]
    assert request.get_header("User-agent") == "beehive/0.1 (personal information hub)"
    assert urlopen.call_args.kwargs["timeout"] == 20
    assert payload == {"products": []}


def test_default_json_fetch_retries_a_transient_service_error():
    url = f"{_COLLECTION_URL}/products.json"
    service_unavailable = HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=None)

    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[service_unavailable, _urlopen_response(b'{"products": []}')],
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep") as sleep,
    ):
        payload = _default_fetch_json(url)

    assert payload == {"products": []}
    assert urlopen.call_count == 2
    sleep.assert_called_once()


def test_default_json_fetch_gives_up_after_the_configured_attempts():
    url = f"{_COLLECTION_URL}/products.json"
    service_unavailable = HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=None)

    with (
        patch(
            "beehive.connectors.http.urllib.request.urlopen",
            side_effect=[service_unavailable] * 3,
        ) as urlopen,
        patch("beehive.connectors.http.time.sleep"),
    ):
        with pytest.raises(ConnectorHttpError) as excinfo:
            _default_fetch_json(url)

    assert urlopen.call_count == 3
    assert excinfo.value.kind is ConnectorHttpErrorKind.TRANSIENT


def test_default_json_fetch_raises_on_invalid_json():
    with patch("beehive.connectors.http.urllib.request.urlopen") as urlopen:
        urlopen.return_value = _urlopen_response(b"not json")
        with pytest.raises(ConnectorHttpError, match="not valid JSON"):
            _default_fetch_json(f"{_COLLECTION_URL}/products.json")
