from __future__ import annotations

import re

from .models import Nutrition, Offer, SearchRequest
from .preferences import EXCLUDED_SALES_CHANNELS, EXCLUDED_SOURCES
from .normalize import amount_from_name, clean, finalize_offer
from .discounts import (apply_quantity_promotion, checkout_prices, discount_summary, distinct_offers,
                        legacy_globus_weight_price, price_is_current)
from .offer_state import availability_observation, catalog_availability_observation, catalog_order_unavailable
from .product_identity import listing_sku
from .product_intent import commodity_relevance, identifier_query, is_sweet_potato_query, sweet_potato_substitution


def normalized_address(value: str | None) -> str:
    """Normalize common address notation without discarding building numbers."""
    value = clean(value or "").lower().replace("ё", "е")
    value = re.sub(r"\b(?:г\.?|город)\s+москва\b", "москва", value)
    value = re.sub(r"\b(?:москва|улица|ул|дом|д)\b\.?", "", value)
    value = re.sub(r"\b(?:корпус|корп)\b\.?", "к", value)
    value = re.sub(r"\b(?:строение|стр)\b\.?", "стр", value)
    return re.sub(r"[^а-яa-z0-9]", "", value)


def delivery_address_matches(offer: Offer, request: SearchRequest) -> bool:
    requested = normalized_address(request.location.address)
    selected = normalized_address(offer.delivery_verified_address)
    return bool(offer.delivery_address_verified and requested and requested == selected)


_COLA_QUERY = re.compile(r"^(?:(?:coca|кока)[ -]?)?(?:кола|cola)$", re.I)
_COLA_WORD = re.compile(r"(?<![а-яa-z])(?:coca[ -]?)?(?:cola|кол[ауы])(?![а-яa-z])", re.I)
_NON_DRINK = re.compile(r"мармелад|конфет|жеват|леден|жвач|драже|шоколад|морожен|сироп|концентрат|ароматизатор|коктейль алкоголь|пивн|слабоалког|энергетич|чипсы|соус|рулет|печенье|набор стакан", re.I)
_NONFOOD = re.compile(r'\bкорм\b|для кошек|для собак|для котят|для щенков|\bмаска\b|шампун|для лица|для волос|для тела|для (?:мытья )?посуды|для стирки|стиральн|\bмыло\b|ополаскиватель|освежитель', re.I)


def cola_search_terms(query):
    q = query.strip().lower()
    if not _COLA_QUERY.fullmatch(q):
        return (query,)
    if q in ("кола", "cola"):
        return ("cola", "кола")
    return ("coca-cola", "кока-кола")


def relevance(offer: Offer, request: SearchRequest) -> bool:
    if request.match_queries:
        return any(relevance(offer, request.model_copy(update={'query': q, 'match_queries': []}))
                   for q in request.match_queries)
    if offer.sales_channel in EXCLUDED_SALES_CHANNELS or offer.source in EXCLUDED_SOURCES:
        return False
    title = clean(offer.name).lower().replace("ё", "е")
    q = request.query.lower().replace("ё", "е").strip()
    if _NONFOOD.search(title) and not _NONFOOD.search(q):
        return False
    if any(clean(x).lower() in title for x in request.exclude if clean(x)):
        return False
    catalog = offer.metrics.get('catalog_read') or {}
    if offer.store_context_verified and catalog.get('scope') == 'published_category' and catalog.get('match_query') == q:
        return True
    if identifier := identifier_query(q):
        kind, value = identifier
        native_sku = offer.catalog_product_id or offer.id
        return bool((kind != 'gtin' and native_sku == value)
                    or (kind != 'sku' and offer.gtin_verified and offer.gtin == value))
    commodity = commodity_relevance(title, q)
    if commodity is not None:
        return commodity
    if _COLA_QUERY.fullmatch(q):
        if not _COLA_WORD.search(title) or _NON_DRINK.search(title):
            return False
        if q not in ("кола", "cola") and not re.search(r"coca[ -]?cola|кока[ -]?кола", title):
            return False
        unit = offer.amount_unit if offer.amount else amount_from_name(title)[1]
        return unit == "ml" or (unit == "unknown" and bool(re.search(r"напиток|газиров|лимонад", title)))
    # A search for plain cottage cheese should not be won by a cheap glazed curd bar.
    if q == "творог":
        return bool(re.search(r"\bтворог\b", title)) and not any(x in title for x in (
            "сырок", "сырник", "десерт", "масса творож", "пирог", "малин", "клубник", "черник", "вишн",
            "персик", "абрикос", "яблок", "банан", "груш", "варень", "сгущен", "шоколад", "ванил", "с сахаром", "сладкий"))
    words = [word for word in q.split() if len(word) > 2]
    if not words:
        return bool(q and re.search(r'(?<!\w)' + re.escape(q) + r'(?!\w)', title))
    return all(word in title or word[:max(3, len(word)-2)] in title for word in words)


def metrics(offer: Offer, request: SearchRequest) -> dict:
    finalize_offer(offer)
    n = offer.nutrition
    known_basis = n.basis in ("100g", "100ml")
    basis_mismatch = (offer.unit_price_unit == "kg" and n.basis == "100ml") or (offer.unit_price_unit == "liter" and n.basis == "100g")
    if basis_mismatch:
        label_unit = "100 г" if n.basis == "100g" else "100 мл"
        price_unit = "литр" if offer.unit_price_unit == "liter" else "кг"
        warning = f"КБЖУ указано на {label_unit}, а цена — за {price_unit}. Без плотности оценка КБЖУ не сравнивается."
        if warning not in offer.warnings:
            offer.warnings.append(warning)
    fields = [k for k in ("kcal", "protein", "fiber") if getattr(n, k) is not None]
    # Missing fiber contributes no evidence to the lower bound; it is NEVER imputed as 0 g.
    components = {}
    if known_basis and not basis_mismatch and n.kcal is not None:
        components["calories"] = 0.25 / (1 + n.kcal / 150)
        if n.kcal > 0 and n.protein is not None:
            components["protein"] = 0.50 * min(1.0, n.protein * 4 / n.kcal / 0.70)
        if n.kcal > 0 and n.fiber is not None:
            components["fiber"] = 0.25 * min(1.0, n.fiber * 100 / n.kcal / 5)
    nutrition_score = round(sum(components.values()) * 100, 2) if "calories" in components else None
    coverage = sum({"calories": .25, "protein": .50, "fiber": .25}[k] for k in components)
    out = {"nutrition_score": nutrition_score, "nutrition_score_upper": round((sum(components.values()) + 1 - coverage) * 100, 2) if nutrition_score is not None else None,
           "nutrition_coverage": round(coverage, 2), "known_nutrients": fields,
           "nutrition_basis_compatible": not basis_mismatch if known_basis else None,
           "protein_per_100kcal": round(n.protein * 100 / n.kcal, 2) if known_basis and n.kcal and n.protein is not None else None,
           "fiber_per_100kcal": round(n.fiber * 100 / n.kcal, 2) if known_basis and n.kcal and n.fiber is not None else None}
    same_basis = (offer.unit_price_unit == "kg" and n.basis == "100g") or (offer.unit_price_unit == "liter" and n.basis == "100ml")
    out["rub_per_25g_protein"] = round(offer.unit_price * 2.5 / n.protein, 2) if same_basis and offer.unit_price and n.protein else None
    edible = offer.edible_amount_g if (offer.edible_amount_evidence and offer.amount_unit == 'g'
        and offer.amount and offer.edible_amount_g and offer.edible_amount_g <= offer.amount
        and offer.price_basis == 'package') else None
    mass_sensitive = bool(edible or re.search(r'тунец|кревет|панцир|ракуш|заливк|рассол|глазур|кост[ьи]', offer.name.lower()))
    out['edible_unit_price_rub_kg'] = round(offer.price_rub * 1000 / edible, 2) if edible else None
    out['edible_amount_g'] = edible
    nutrient_amount = edible if n.mass_scope == 'edible' else offer.amount
    compatible_mass = bool(edible) if n.mass_scope == 'edible' else (
        not mass_sensitive or n.mass_scope == 'as_sold')
    if not compatible_mass:
        out['rub_per_25g_protein'] = None
    elif n.mass_scope == 'edible' and edible and n.basis == '100g' and n.protein:
        out['rub_per_25g_protein'] = round(offer.price_rub * 2500 / (edible * n.protein), 2)
    out['package_kcal'] = round(n.kcal * nutrient_amount / 100, 1) if (same_basis and compatible_mass
        and n.kcal is not None and nutrient_amount and offer.price_basis == 'package') else None
    out['nutrition_mass_compatible'] = bool(compatible_mass)
    # The payable amount only exists if all required charges and minimums are known.
    quote = checkout_prices(offer.model_dump(), request.quantity, allow_loyalty=request.allow_loyalty)
    goods_total = quote['total_rub'] if offer.price_basis in ('package', 'piece') else None
    out['price_options'] = quote['price_options']
    out["goods_total_rub"] = round(goods_total, 2) if goods_total else None
    is_delivery = offer.fulfillment in ("delivery", "delivery_candidate")
    min_ok = offer.minimum_order_rub is not None and goods_total is not None and goods_total >= offer.minimum_order_rub
    out["checkout_total_rub"] = round(goods_total + offer.delivery_fee_rub, 2) if is_delivery and goods_total and offer.delivery_fee_rub is not None and min_ok else (round(goods_total, 2) if not is_delivery and goods_total else None)
    out["delivery_total_known"] = bool(is_delivery and out["checkout_total_rub"] is not None)
    out["comparison_unit_price"] = offer.unit_price
    if quote["unit_rub"] is None:
        out["comparison_unit_price"] = None
    out["comparison_includes_delivery"] = False
    out["catalog_only"] = request.catalog_only
    from .field_feedback import shelf_assessment
    out['shelf_assessment']=shelf_assessment(offer)
    for key in ('field_feedback', 'catalog_read', 'nutrition_observation', 'nutrition_evidence', 'weight_price'):
        if offer.metrics.get(key):
            out[key] = offer.metrics[key]
    if catalog := catalog_availability_observation(offer.model_dump()):
        out['catalog_availability'] = catalog
    from .product_media import saved_photo
    if photo := saved_photo(offer):
        out['product_photo'] = photo
    if not request.catalog_only and is_delivery and out["delivery_total_known"] and offer.amount and offer.amount_unit in ("g", "ml"):
        out["comparison_unit_price"] = round(out["checkout_total_rub"] * 1000 / (offer.amount * request.quantity), 2)
        out["comparison_includes_delivery"] = True
    out["verification"] = {"store_context_verified": offer.store_context_verified,
                           "delivery_address_matches": delivery_address_matches(offer, request),
                           "evidence_urls": offer.evidence_urls}
    return out


def access_group(offer: Offer, request: SearchRequest, stock=None) -> str:
    if stock is None:
        stock = availability_observation(offer.model_dump())
    stock_state = stock['state']
    if stock_state == "unavailable":
        return "unavailable"
    if request.catalog_only:
        if offer.fulfillment == "pickup" and offer.store_context_verified and offer.store and offer.store.address and offer.store.distance_m is not None and offer.store.distance_m <= request.location.radius_m:
            return "nearby_catalog"
        selected = normalized_address(offer.catalog_verified_address)
        if (offer.catalog_context_verified and selected and selected == normalized_address(request.location.address)) or delivery_address_matches(offer, request):
            return "address_catalog"
        return "catalog_only"
    if offer.fulfillment == "pickup" and offer.store and offer.store.distance_m is not None and offer.store.distance_m <= request.location.radius_m:
        verified_store = offer.store_context_verified and bool(offer.store.id and offer.store.address)
        return "nearby_confirmed" if verified_store and stock_state == "available" else "nearby_unconfirmed"
    if offer.fulfillment == "delivery" and delivery_address_matches(offer, request) and stock_state == "available":
        return "delivery_confirmed"
    if offer.fulfillment in ("delivery", "delivery_candidate"):
        return "delivery_unconfirmed"
    return "catalog_only"


def rank(offers: list[Offer], request: SearchRequest) -> dict:
    accepted, alternatives, excluded, basis_mismatches = [], [], 0, 0
    check_substitutions = not request.match_queries and is_sweet_potato_query(request.query)
    for o in offers:
        if (o.price_is_reference_only or o.price_audience == "personal" or not price_is_current(o.price_valid_until)
                or o.source == "globus" and legacy_globus_weight_price(o.model_dump())
                or (o.metrics.get('field_feedback') or {}).get('blocks_recommendation')):
            excluded += 1
            continue
        o = apply_quantity_promotion(o, request)
        evidence = o.metrics.get('nutrition_evidence')
        if isinstance(evidence,dict) and evidence.get('state') == 'conflicting':
            o = o.model_copy(update={'nutrition':Nutrition()})
        if request.pyaterochka_store and not (
            o.source == "pyaterochka" and o.sales_channel in ("direct", "edadeal") and o.fulfillment == "pickup"
            and o.store_context_verified and o.store and (request.pyaterochka_store == "nearby" or o.store.id == request.pyaterochka_store)
            and o.store.distance_m is not None and o.store.distance_m <= request.location.radius_m
        ):
            excluded += 1
            continue
        payload = o.model_dump()
        stock = availability_observation(payload)
        if catalog_order_unavailable(catalog_availability_observation(payload)):
            excluded += 1
            continue
        matches = relevance(o, request)
        substitution = False
        if check_substitutions and not matches:
            title = clean(o.name).lower().replace('ё', 'е')
            substitution = (o.source not in EXCLUDED_SOURCES and o.sales_channel not in EXCLUDED_SALES_CHANNELS
                and sweet_potato_substitution(title, request.query)
                and not any(clean(x).lower() in title for x in request.exclude if clean(x)))
        if (not matches and not substitution) or stock['state'] == 'unavailable' or (o.requires_loyalty and not request.allow_loyalty):
            excluded += 1
            continue
        o.metrics = metrics(o, request)
        if o.metrics["nutrition_basis_compatible"] is False:
            basis_mismatches += 1
            if any(value is not None for value in (request.max_kcal, request.min_protein, request.min_fiber)):
                excluded += 1
                continue
        n = o.nutrition
        if request.max_price_per_kg is not None and (o.unit_price_unit != "kg" or o.unit_price is None or o.unit_price > request.max_price_per_kg):
            excluded += 1
            continue
        missing_or_out = False
        for field, bound, is_max in [("kcal", request.max_kcal, True), ("protein", request.min_protein, False), ("fiber", request.min_fiber, False)]:
            if bound is None:
                continue
            value = getattr(n, field)
            if n.basis == "unknown" or value is None or (value > bound if is_max else value < bound):
                missing_or_out = True
        if missing_or_out:
            excluded += 1
            continue
        o.metrics["access_group"] = access_group(o, request, stock)
        o.metrics["availability_observation"] = stock
        if substitution:
            alternatives.append(o)
            excluded += 1
        else:
            accepted.append(o)
    # Never compare rubles/kg to rubles/liter, nor the price of an unknown-size pack to kg.
    best_by_unit = {}
    for o in accepted:
        if o.metrics["comparison_unit_price"] and o.unit_price_unit:
            group = o.metrics["access_group"]
            key = (group, o.unit_price_unit)
            best_by_unit[key] = min(best_by_unit.get(key, float("inf")), o.metrics["comparison_unit_price"])
    for o in accepted:
        price_score = (best_by_unit[(o.metrics["access_group"], o.unit_price_unit)] / o.metrics["comparison_unit_price"] * 100) if o.metrics["comparison_unit_price"] and o.unit_price_unit else None
        ns = o.metrics["nutrition_score"]
        o.metrics["price_score"] = round(price_score, 2) if price_score is not None else None
        o.metrics["balanced_score"] = round(.55 * price_score + .45 * ns, 2) if price_score is not None and ns is not None else None
    groups = {key: [o for o in accepted if o.metrics["access_group"] == key] for key in ["nearby_catalog", "address_catalog", "nearby_confirmed", "delivery_confirmed", "nearby_unconfirmed", "delivery_unconfirmed", "catalog_only"]}
    eligible_groups = ("nearby_confirmed", "delivery_confirmed") if request.verified_only else ("nearby_confirmed", "delivery_confirmed", "nearby_unconfirmed", "delivery_unconfirmed", "catalog_only")
    if request.catalog_only:
        eligible_groups = ("nearby_catalog", "address_catalog") if request.verified_only else ("nearby_catalog", "address_catalog", "catalog_only")
    preferred = next((key for key in eligible_groups if groups[key]), None)
    def ordered(items, mode):
        def key(o):
            unit = {"kg": 0, "liter": 1, "piece": 2, None: 3}[o.unit_price_unit]
            if mode == "price":
                delivery = o.fulfillment in ("delivery", "delivery_candidate")
                return (unit, (not request.catalog_only) and delivery and not o.metrics["delivery_total_known"], o.metrics["comparison_unit_price"] if o.metrics["comparison_unit_price"] is not None else float("inf"), o.store.distance_m if o.store and o.store.distance_m is not None else float("inf"))
            value = o.metrics["nutrition_score" if mode == "nutrition" else "balanced_score"]
            return (unit, value is None, -(value or 0), o.unit_price or float("inf"))
        return sorted(items, key=key)
    selected = groups.get(preferred, [])
    winners = {}
    for mode in ("price", "nutrition", "balanced"):
        candidates = [o for o in selected if (o.metrics["comparison_unit_price"] is not None if mode == "price" else o.metrics["nutrition_score" if mode == "nutrition" else "balanced_score"] is not None)]
        if not request.catalog_only and mode in ("price", "balanced") and preferred in ("delivery_confirmed", "delivery_unconfirmed"):
            priced_units = {o.unit_price_unit for o in candidates if o.metrics["delivery_total_known"]}
            candidates = [o for o in candidates if o.unit_price_unit not in priced_units or o.metrics["delivery_total_known"]]
        # Each unit gets its own winner. A liter is never assumed to weigh a kilogram.
        winners[mode] = {unit: ordered([o for o in candidates if o.unit_price_unit == unit], mode)[0] for unit in ("kg", "liter", "piece") if any(o.unit_price_unit == unit for o in candidates)}
    # Compute branch coverage before the global display limit is applied.
    branch_offers = {}
    for offer in groups["nearby_catalog"]:
        if offer.source == "pyaterochka" and offer.store:
            branch_offers.setdefault(offer.store.id, []).append(offer)
    store_prices = {}
    shared = {}
    for code, items in branch_offers.items():
        unit_choices = {u: min((o for o in items if o.unit_price_unit == u and o.unit_price),
                              key=lambda o: o.unit_price, default=None) for u in ("kg", "liter", "piece")}
        store_prices[code] = {"matched": len(items), "best": {k:v for k,v in unit_choices.items() if v}}
        for o in items:
            if not o.amount or not o.unit_price or not o.catalog_product_id:
                continue
            key = listing_sku(o)
            same = shared.setdefault(key, {})
            listing = (code, o.sales_channel)
            if listing not in same or o.price_rub < same[listing].price_rub:
                same[listing] = o
    comparisons = [sorted(v.values(), key=lambda o: (o.price_rub, o.store.distance_m or 0))
                   for v in shared.values() if len({code for code, _ in v}) > 1]
    comparisons.sort(key=lambda v: (-len(v), -(v[-1].price_rub-v[0].price_rub), v[0].name))
    from .market import attach_market
    market_comparisons = attach_market([o for group in eligible_groups for o in groups[group]])
    deal_result = {}
    if request.match_queries:
        from .deals import shortlist
        deal_result = shortlist({'groups': groups}, request.purpose, request.limit)
    # Branch duplicates must not consume the display limit. Coverage, winners
    # and branch comparisons above still use the full accepted observation set.
    display_groups = {key: distinct_offers(ordered(items, request.mode), request.limit) for key, items in groups.items()}
    from .market import price_row
    alternative_rows, _ = distinct_offers(
        sorted((o for o in alternatives if o.metrics['access_group'] in eligible_groups), key=lambda o: o.name),
        request.limit)
    return {**deal_result, "substitutions": [price_row(o) for o in alternative_rows], "market_comparisons": market_comparisons[:request.limit],
            "accepted_branch_ids": sorted({o.store.id for group in ('nearby_catalog', 'nearby_confirmed') for o in groups[group] if o.store}),
            "pyaterochka_branch_prices": store_prices, "pyaterochka_same_products": comparisons[:request.limit],
            **discount_summary(groups, eligible_groups, request.limit),
            "preferred_group": preferred, "winners": winners,
            "recommendation_status": "catalog" if request.catalog_only and preferred in ("nearby_catalog", "address_catalog") else "confirmed" if preferred in ("nearby_confirmed", "delivery_confirmed") else ("exploratory" if preferred else "none"),
            "recommendation_note": "Сравнение цен и КБЖУ выбранного каталога, без проверки оформления и стоимости доставки." if request.catalog_only else "Рекомендации требуют наличия в конкретном магазине в радиусе или доставки на проверенный адрес. Неподтверждённые предложения показаны отдельно." if request.verified_only else "Разрешён выбор среди неподтверждённых кандидатов; проверьте магазин, наличие и адрес доставки.",
            "groups": {k: v[0] for k, v in display_groups.items()},
            "group_distinct_counts": {k: v[1] for k, v in display_groups.items()},
            "matched_offers": len(accepted), "excluded_offers": excluded,
            "nutrition_basis_mismatch_offers": basis_mismatches,
            "nutrition_basis_note": f"У {basis_mismatches} найденных товаров единицы КБЖУ и цены различаются. Их оценка КБЖУ не сравнивается без плотности; фильтры КБЖУ исключают такие товары." if basis_mismatches else "",
            "group_counts": {k: len(v) for k, v in groups.items()}}
