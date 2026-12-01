"""
Bundle SKU splitting for combo variants.

Shopify sells pendant+chain / pendant+cord combos as a single variant whose SKU is a
comma-separated list of the SAP item codes it contains (e.g. "MOD-0000007,FG-0000909").
SAP has no such item, so every document line built from one of these SKUs must be
expanded into one line per component.

Shopify only gives us the combined price, so the line total is split across the
components in the ratio of their SAP price-list prices (list 1 for local / EGP,
list 7 for international / USD, per configurations.json). The last component absorbs
the rounding remainder so the split always adds back up to what the customer paid.
"""

import json
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Tuple

from app.core.config import config_settings
from app.services.sap.client import sap_client
from app.services.shopify.multi_store_client import multi_store_shopify_client
from app.utils.logging import logger

# (item_code, price_list) -> price. Prices change rarely and a sync run is short-lived.
# ponytail: process-lifetime cache, add TTL/invalidation if a run ever spans a price update.
_price_cache: Dict[Tuple[str, int], Decimal] = {}

_CENT = Decimal("0.01")


def is_bundle(sku: Any) -> bool:
    """True if this SKU packs more than one SAP item code."""
    return bool(sku) and "," in str(sku)


def split_sku(sku: Any) -> List[str]:
    """["MOD-0000007", "FG-0000909"] — a plain SKU yields a single-element list."""
    return [code.strip() for code in str(sku or "").split(",") if code.strip()]


def _price_list_for(store_key: str) -> int:
    store = config_settings.get_store_by_name(store_key)
    return getattr(store, "price_list", 1) if store else 1


def _collect_skus(order_node: Dict[str, Any]) -> Iterable[str]:
    for item_edge in order_node.get("lineItems", {}).get("edges", []):
        item = item_edge.get("node", {})
        sku = item.get("sku") or (item.get("variant") or {}).get("sku")
        if sku:
            yield sku


async def load_prices(codes: Iterable[str], store_key: str) -> None:
    """Warm the price cache for these item codes. Batched - one `or` chain per 50 codes,
    because a few hundred item codes in a single $filter overflows the URL."""
    price_list = _price_list_for(store_key)
    missing = sorted({code for code in codes if (code, price_list) not in _price_cache})
    if not missing:
        return

    for start in range(0, len(missing), 50):
        chunk = missing[start:start + 50]
        filter_query = " or ".join(f"ItemCode eq '{code}'" for code in chunk)
        # Without Prefer the Service Layer pages at 20 rows and silently drops the rest of
        # the chunk - the missing items then look like items that simply have no price.
        result = await sap_client._make_request(
            "GET", "Items",
            params={"$filter": filter_query, "$select": "ItemCode,ItemPrices"},
            headers={"Prefer": "odata.maxpagesize=50"}
        )
        if result.get("msg") != "success":
            logger.error(f"Failed to load SAP prices for items {chunk}: {result.get('error')}")
            continue

        for item in (result.get("data") or {}).get("value", []):
            for entry in item.get("ItemPrices", []):
                if entry.get("PriceList") == price_list:
                    _price_cache[(item["ItemCode"], price_list)] = Decimal(str(entry.get("Price") or 0))

    logger.info(f"Loaded SAP price list {price_list} for {len(missing)} item(s)")


def price_of(item_code: str, store_key: str) -> Decimal:
    """Cached SAP price-list price for one item, or None if load_prices never found it."""
    return _price_cache.get((item_code, _price_list_for(store_key)))


async def prefetch_prices(order_node: Dict[str, Any], store_key: str) -> None:
    """Warm the price cache for every bundle component in an order, in one SAP call.

    Best-effort: a failure here is not fatal, split_line() raises later if a price
    it needs is genuinely unavailable.
    """
    await load_prices(
        (code for sku in _collect_skus(order_node) if is_bundle(sku) for code in split_sku(sku)),
        store_key,
    )


async def load_curation_components(order_node: Dict[str, Any], store_key: str) -> None:
    """Attach Simple Bundles' component list to each line carrying picks, for collapse_groups.

    A separate query, only for orders that have such lines: in the batch order query the
    metafield pushes Shopify's cost past its 1000-point limit.
    """
    items = [
        e["node"] for e in order_node.get("lineItems", {}).get("edges", [])
        if (e["node"].get("variant") or {}).get("id")
        and any(not a["key"].startswith("_") for a in e["node"].get("customAttributes") or [])
    ]
    if not items:
        return
    result = await multi_store_shopify_client.execute_query(
        store_key,
        'query($ids: [ID!]!) { nodes(ids: $ids) { ... on ProductVariant { id '
        'metafield(namespace: "simple_bundles", key: "bundled_variants") { value } } } }',
        {"ids": sorted({item["variant"]["id"] for item in items})},
    )
    if result.get("msg") != "success":
        raise ValueError(f"Could not load Simple Bundles components: {result.get('error')}")
    by_id = {node["id"]: node.get("metafield") for node in result["data"]["nodes"] if node}
    for item in items:
        item["variant"]["metafield"] = by_id.get(item["variant"]["id"])


def _simple_bundles_parent(item: Dict[str, Any]) -> str:
    """Line id of the bundle this line is a fully discounted Simple Bundles component of, or ""."""
    if Decimal(item["discountedUnitPriceSet"]["shopMoney"]["amount"]) != 0:
        return ""
    for allocation in item.get("discountAllocations") or []:
        # The app labels each component's discount "Simple Bundles: <bundle> | ID: <parent line id>".
        title = (allocation.get("discountApplication") or {}).get("manualTitle") or ""
        match = re.match(r"Simple Bundles:.*\bID: (\d+)$", title)
        if match:
            return f"gid://shopify/LineItem/{match.group(1)}"
    return ""


def collapse_groups(order_node: Dict[str, Any]) -> None:
    """Fold each build (Heirlooms on the web, Simple Bundles on POS) into its parent line, as a combo SKU.

    The options app sells a build as a priced parent line - a Shopify-only SKU that is not
    in SAP - plus one zero-priced line per chosen component, all sharing a lineItemGroup.
    Simple Bundles & Kits instead edits the order to add each component at full price with
    a 100% discount that names the parent line.
    The parent's SKU becomes the components' SAP codes and the component lines are dropped,
    so the parent's price is split across the components like any combo SKU, on the
    invoice and the credit note alike. Components with their own price stay as normal
    lines. Mutates order_node; running it twice is a no-op.
    """
    edges = order_node.get("lineItems", {}).get("edges", [])
    parents: Dict[str, Dict[str, Any]] = {}
    children: Dict[str, List[Dict[str, Any]]] = {}
    by_id = {edge.get("node", {}).get("id"): edge.get("node", {}) for edge in edges}
    for edge in edges:
        item = edge.get("node", {})
        group = item.get("lineItemGroup") or {}
        if not group.get("id") or not group.get("variantSku"):
            parent_id = _simple_bundles_parent(item)
            if parent_id in by_id:
                parents[parent_id] = by_id[parent_id]
                children.setdefault(parent_id, []).append(item)
            continue
        if item.get("sku") == group["variantSku"]:
            parents[group["id"]] = item
        elif Decimal(item["originalUnitPriceSet"]["shopMoney"]["amount"]) == 0:
            children.setdefault(group["id"], []).append(item)

    folded_ids = set()
    for group_id, parent in parents.items():
        codes = []
        for child in children.get(group_id, []):
            per_build, remainder = divmod(child["quantity"], parent["quantity"])
            if remainder or not child.get("sku"):
                raise ValueError(
                    f"Build '{parent.get('name')}' component '{child.get('name')}' has SKU "
                    f"'{child.get('sku')}' and qty {child['quantity']} for {parent['quantity']} build(s) - cannot split"
                )
            codes += [child["sku"]] * per_build
            folded_ids.add(child["id"])
        if not codes:
            continue
        # Written to each component's SAP line, so the line shows which build it came from.
        parent["bundle_parent"] = f"{parent.get('name')} ({parent['sku']})"[:100]
        logger.info(f"Build {parent['bundle_parent']} x{parent['quantity']} -> components {codes}")
        parent["sku"] = ",".join(codes)

    # Web curations: one line with the parent SKU; the picks are only names in its attributes
    # ("Charms: Halo Charm, Rhea Charm"). Simple Bundles' bundled_variants maps each name to its SKU.
    for edge in edges:
        item = edge.get("node", {})
        metafield = (item.get("variant") or {}).get("metafield")
        if not metafield or item.get("bundle_parent") or is_bundle(item.get("sku")):
            continue
        by_title = {v["product_title"]: v["sku"] for v in json.loads(metafield["value"])}
        picks = [name.strip() for attr in item.get("customAttributes") or [] if not attr["key"].startswith("_")
                 for name in attr["value"].split(",") if name.strip()]
        unknown = [name for name in picks if not by_title.get(name)]
        if unknown or not picks:
            raise ValueError(
                f"Curation '{item.get('name')}' ({item.get('sku')}): picks {unknown or 'none'} not found "
                f"in its Simple Bundles components {sorted(by_title)}"
            )
        item["bundle_parent"] = f"{item.get('name')} ({item.get('sku')})"[:100]
        logger.info(f"Curation {item['bundle_parent']} -> picks {picks}")
        item["sku"] = ",".join(by_title[name] for name in picks)

    if folded_ids:
        order_node["lineItems"]["edges"] = [e for e in edges if e.get("node", {}).get("id") not in folded_ids]
        # The components' 100% discounts went with them - don't report them on the invoice.
        applications = order_node.get("discountApplications")
        if applications:
            applications["edges"] = [
                e for e in applications["edges"]
                if not (e["node"].get("manualTitle") or "").startswith("Simple Bundles:")
            ]


def split_line(sku: Any, unit_price: Decimal, store_key: str) -> List[Tuple[str, Decimal, Decimal]]:
    """Split one line into [(item_code, unit_price, share)] — one tuple per component.

    `share` is the component's fraction of the line, for splitting amount fields that
    ride alongside the price (discount amounts). Percentages need no splitting.

    A plain (non-bundle) SKU comes back unchanged as a single component with share 1.
    Raises ValueError if a component's SAP price is unavailable, so the caller fails the
    document loudly rather than posting a wrong split.
    """
    codes = split_sku(sku)
    if len(codes) <= 1:
        return [(codes[0] if codes else str(sku), Decimal(unit_price), Decimal(1))]

    price_list = _price_list_for(store_key)
    prices = [_price_cache.get((code, price_list)) for code in codes]
    if any(price is None for price in prices):
        unknown = [code for code, price in zip(codes, prices) if price is None]
        raise ValueError(
            f"No SAP price list {price_list} entry for bundle component(s) {unknown} of SKU '{sku}'"
        )

    reference_total = sum(prices)
    if reference_total <= 0:
        raise ValueError(
            f"SAP price list {price_list} totals {reference_total} for bundle SKU '{sku}' - cannot split"
        )

    unit_price = Decimal(unit_price)
    lines: List[Tuple[str, Decimal, Decimal]] = []
    allocated = Decimal(0)
    for index, (code, price) in enumerate(zip(codes, prices)):
        share = price / reference_total
        if index == len(codes) - 1:
            component_price = unit_price - allocated  # absorbs the rounding remainder
        else:
            component_price = (unit_price * share).quantize(_CENT, rounding=ROUND_HALF_UP)
            allocated += component_price
        lines.append((code, component_price, share))

    logger.info(
        f"Split bundle SKU '{sku}' @ {unit_price} into "
        + ", ".join(f"{code}={price}" for code, price, _ in lines)
    )
    return lines


def split_line_discounted(sku: Any, unit_price: Decimal, quantity: Any, discount_percent: Any,
                          store_key: str) -> List[Tuple[str, Decimal, Decimal, Any]]:
    """split_line, plus each component's own DiscountPercent.

    One shared percent on every component lets SAP round each component line on its own,
    so the document drifts a cent off what was paid. Instead the line's net total is split
    like the price and each component gets the percent that lands exactly on its share.
    SAP keeps 6 decimals of DiscountPercent, well within a cent at any realistic price.
    """
    gross = split_line(sku, unit_price, store_key)
    if len(gross) == 1 or not discount_percent:
        return [(code, price, share, discount_percent) for code, price, share in gross]
    qty = Decimal(str(quantity))
    net_total = (Decimal(unit_price) * qty * (1 - Decimal(str(discount_percent)) / 100)).quantize(_CENT, ROUND_HALF_UP)
    result = []
    for (code, price, share), (_, net, _) in zip(gross, split_line(sku, net_total, store_key)):
        line_gross = price * qty
        percent = (1 - net / line_gross) * 100 if line_gross else Decimal(str(discount_percent))
        result.append((code, price, share, float(max(percent, Decimal(0)).quantize(Decimal("0.000001")))))
    return result


def demo():
    """Self-check: run with `python -m app.sync.sales.bundle_sku`."""
    _price_cache[("MOD-0000007", 1)] = Decimal("1500")
    _price_cache[("FG-0000909", 1)] = Decimal("3900")
    # #13777 / #13562 components, at their SAP list 1 prices.
    _price_cache[("MOD-0000013", 1)] = Decimal("4700")
    _price_cache[("FG-0000919", 1)] = Decimal("3200")
    _price_cache[("FG-0000917", 1)] = Decimal("3800")
    _price_cache[("FG-0000923", 1)] = Decimal("3200")
    _price_cache[("FG-0000918", 1)] = Decimal("3800")

    # Discounted combo: the component lines, rounded per line like SAP, add up to exactly what was paid.
    for sku, price, qty, pct, paid in [
        ("MOD-0000013,FG-0000919,FG-0000917", "8800", 1, 10.0, "7920.00"),                        # #13777: was 7920.01
        ("MOD-0000013,FG-0000923,FG-0000918,FG-0000919,FG-0000917", "12800", 1, 10.0, "11520.00"),  # #13562: was 11519.99
        ("MOD-0000013,FG-0000919,FG-0000917", "8800", 3, 27.272727, "19200.00"),
        ("MOD-0000007,FG-0000909", "5400", 2, 33.333333, "7200.00"),
    ]:
        lines = split_line_discounted(sku, Decimal(price), qty, pct, "local")
        sap_total = sum((p * qty * (1 - Decimal(str(d)) / 100)).quantize(_CENT, ROUND_HALF_UP) for _, p, _, d in lines)
        assert sap_total == Decimal(paid), (sku, sap_total, lines)
    assert split_line_discounted("FG-0000909", Decimal("3900"), 1, 10.0, "local") == [("FG-0000909", Decimal("3900"), Decimal(1), 10.0)]

    # Plain SKU passes through untouched.
    assert split_line("FG-0000909", Decimal("3900"), "local") == [("FG-0000909", Decimal("3900"), Decimal(1))]

    # Bundle at list price splits into the exact component prices.
    split = split_line("MOD-0000007,FG-0000909", Decimal("5400"), "local")
    assert [(c, p) for c, p, _ in split] == [("MOD-0000007", Decimal("1500")), ("FG-0000909", Decimal("3900"))], split

    # Discounted bundle still adds back up to what was paid.
    for paid in ("4860", "5400", "0.03", "1234.57", "999.99"):
        split = split_line("MOD-0000007,FG-0000909", Decimal(paid), "local")
        assert sum(p for _, p, _ in split) == Decimal(paid), (paid, split)

    # Order of the codes in the SKU does not matter.
    reversed_split = split_line("FG-0000909,MOD-0000007", Decimal("5400"), "local")
    assert dict((c, p) for c, p, _ in reversed_split) == {"MOD-0000007": Decimal("1500"), "FG-0000909": Decimal("3900")}

    # An unpriced component fails loudly instead of guessing.
    try:
        split_line("MOD-0000007,FG-9999999", Decimal("5400"), "local")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for unpriced component")

    # Build: priced parent + zero-priced components in one group fold into a combo SKU.
    def line(line_id, sku, price, qty=1, group="g1", discounted=None, discount=None):
        return {"node": {"id": line_id, "name": sku, "sku": sku, "quantity": qty,
                         "originalUnitPriceSet": {"shopMoney": {"amount": price}},
                         "discountedUnitPriceSet": {"shopMoney": {"amount": price if discounted is None else discounted}},
                         "discountAllocations": [{"discountApplication": {"manualTitle": discount}}] if discount else [],
                         "lineItemGroup": {"id": group, "variantSku": "BUILD"} if group else None}}
    order = {"lineItems": {"edges": [
        line("p", "BUILD", "18800.0", 2), line("c1", "MOD-0000007", "0.0", 2),
        line("c2", "FG-0000909", "0.0", 4), line("c3", "FG-0000909", "500.0", 2),
        line("x", "FG-0000001", "3000.0", group=None)]}}
    collapse_groups(order)
    nodes = {e["node"]["id"]: e["node"] for e in order["lineItems"]["edges"]}
    assert list(nodes) == ["p", "c3", "x"], nodes  # priced add-on and loose item untouched
    assert nodes["p"]["sku"] == "MOD-0000007,FG-0000909,FG-0000909", nodes["p"]
    assert nodes["p"]["bundle_parent"] == "BUILD (BUILD)"
    collapse_groups(order)  # idempotent
    assert nodes["p"]["sku"] == "MOD-0000007,FG-0000909,FG-0000909" and len(order["lineItems"]["edges"]) == 3
    split = split_line(nodes["p"]["sku"], Decimal("18800"), "local")
    assert sum(p for _, p, _ in split) == Decimal("18800"), split

    # A component quantity that is not a whole multiple of the builds fails loudly.
    try:
        collapse_groups({"lineItems": {"edges": [line("p", "BUILD", "100", 2), line("c", "FG-0000909", "0", 3)]}})
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for uneven component quantity")

    # Simple Bundles (POS): components at full price, 100% off, discount names the parent line.
    sb = "Simple Bundles: Essential Necklace Curation | ID: 111"
    order = {"discountApplications": {"edges": [{"node": {"manualTitle": sb}}, {"node": {"manualTitle": "Staff"}}]},
             "lineItems": {"edges": [
        line("gid://shopify/LineItem/111", "Esscollpen", "15600.0", group=None),
        line("c1", "FG-0000909", "7500.0", group=None, discounted="0.0", discount=sb),
        line("c2", "MOD-0000007", "10700.0", group=None, discounted="0.0", discount=sb),
        line("x", "FG-0000001", "3000.0", group=None, discounted="0.0", discount="Staff")]}}  # other 100% discount: untouched
    collapse_groups(order)
    nodes = {e["node"]["id"]: e["node"] for e in order["lineItems"]["edges"]}
    assert list(nodes) == ["gid://shopify/LineItem/111", "x"], nodes
    assert nodes["gid://shopify/LineItem/111"]["sku"] == "FG-0000909,MOD-0000007"
    assert [e["node"]["manualTitle"] for e in order["discountApplications"]["edges"]] == ["Staff"]
    collapse_groups(order)  # idempotent
    assert nodes["gid://shopify/LineItem/111"]["sku"] == "FG-0000909,MOD-0000007" and len(order["lineItems"]["edges"]) == 2

    # Web curation: single line, picks named in attributes, resolved via Simple Bundles' component list.
    pool = json.dumps([{"product_title": "House Studs", "sku": "MOD-0000007"}, {"product_title": "Rhea Charm", "sku": "FG-0000909"}])
    curation = line("w", "signaturehoops", "8800.0", group=None)
    curation["node"]["customAttributes"] = [{"key": "Base", "value": "House Studs"},
                                            {"key": "Charms", "value": "Rhea Charm, Rhea Charm"}, {"key": "_tpo_add_by", "value": "1"}]
    curation["node"]["variant"] = {"metafield": {"value": pool}}
    order = {"lineItems": {"edges": [curation, line("x", "FG-0000001", "3000.0", group=None)]}}
    collapse_groups(order)
    assert curation["node"]["sku"] == "MOD-0000007,FG-0000909,FG-0000909", curation
    collapse_groups(order)  # idempotent
    assert curation["node"]["sku"] == "MOD-0000007,FG-0000909,FG-0000909" and len(order["lineItems"]["edges"]) == 2

    # A pick missing from the component list fails loudly instead of guessing.
    curation = line("w", "Signchaincharm", "18800.0", group=None)
    curation["node"]["customAttributes"] = [{"key": "Base", "value": "House Collar Necklace"}]
    curation["node"]["variant"] = {"metafield": {"value": pool}}
    try:
        collapse_groups({"lineItems": {"edges": [curation]}})
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for unknown curation pick")

    print("bundle_sku demo OK")


if __name__ == "__main__":
    demo()
