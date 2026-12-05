import json

import pytest

from grocery.models import SearchRequest
from grocery.ozon_fresh import (OzonFresh, READ_STATE, fresh_search_path, label_nutrition, money, parse_product,
                                parse_product_fields, parse_tiles, widget_nutrition)
from grocery.ranking import access_group


def widget_page(**states):
    return {"widgetStates": {name + "-12-default-1": json.dumps(value, ensure_ascii=False) for name, value in states.items()}}


def product_page(**changes):
    state = {"price": {"price": "129,99 ₽"}, "cardPrice": {"price": "109 ₽"},
             "originalPrice": "159 ₽", "isAvailable": True, **changes}
    return widget_page(webDetailSKU={"text": "Артикул: 123456789"}, webProductHeading={"title": "Творог 5% 200 г"},
                       webPrice=state)


def test_bank_price_requires_loyalty_only_when_ordinary_price_missing():
    detail = parse_product(product_page(), "123456789")
    assert detail["price"] == 129.99 and detail["regular_price"] == 159
    assert detail["requires_loyalty"] is False and detail["available"] is True
    card_only = parse_product(product_page(price=None), "123456789")
    assert card_only["price"] == 109 and card_only["requires_loyalty"] is True
    assert parse_product(product_page(), "999999999") is None


@pytest.mark.parametrize("gallery_sku", ["123456789", "123456788", None])
def test_native_gallery_supplies_only_images_of_the_exact_product(gallery_sku):
    detail = product_page()
    cover = "https://ir.ozone.ru/s3/cover.webp"
    back = "https://ir.ozone.ru/s3/back.webp"
    detail["widgetStates"]["webGallery-1"] = json.dumps({
        "sku": gallery_sku, "coverImage": cover, "images": [
            {"src": cover, "alt": "Творог 5% 200 г"},
            {"src": "https://other.invalid/image.webp"}, {"src": back},
        ],
    })
    detail["widgetStates"]["webListPhotos-1"] = json.dumps({"images": [{"src": "https://ir.ozone.ru/s3/review.webp"}]})
    item = parse_product(detail, "123456789")
    assert item["price"] == 129.99
    assert item.get("images") == ([cover, back] if gallery_sku == "123456789" else [])


def test_currency_ranges_and_per_weight_price_do_not_become_package_price():
    assert money({"price": {"text": "1 299,90 ₽"}}) == 1299.90
    assert all(money(x) is None for x in ("от 100 ₽", "100–150 ₽", "100 ₽/кг", "100 ₽ / 100 г", "100 ₽ за 0,5 л", "$100", "100"))


def test_declared_tiles_exclude_unlabeled_text_and_recommendations():
    data = widget_page(tileGridDesktop={"items": [
        {"sku": 123456789, "mainState": [{"id": "name", "text": "Творог 200 г"},
             {"text": "Осталось 100000 штук на складе"}, {"price": [{"textStyle": "ORIGINAL_PRICE", "text": "199 ₽"},
               {"textStyle": "PRICE", "text": "99 ₽"}]}]},
        {"sku": 123456788, "text": "Творог неизвестный 100 г", "price": "50 ₽"},
    ]}, recommendedProducts={"items": [{"sku": 111111111, "id": "name", "text": "Творог рекомендованный"}]})
    assert parse_tiles(data) == [{"id": "123456789", "name": "Творог 200 г", "tile_price": 99, "old_price": 199}]


def test_nutrition_needs_explicit_label_basis_and_missing_fiber_stays_unknown():
    data = product_page()
    data["widgetStates"]["webShortCharacteristics-1"] = json.dumps({"characteristics": [
        {"title": {"content": "Пищевая ценность на 100 г"}, "values": [{"text": "Белки: 17 г; Жиры: 5 г; Углеводы: 3 г; 125 ккал"}]}]})
    n = parse_product(data, "123456789")["nutrition"]
    assert n.basis == "100g" and n.protein == 17 and n.kcal == 125 and n.fiber is None
    data["widgetStates"]["webShortCharacteristics-1"] = json.dumps({"characteristics": [
        {"title": {"content": "Пищевая ценность"}, "values": [{"text": "Белки: 17 г; 125 ккал"}]}]})
    n = parse_product(data, "123456789")["nutrition"]
    assert n.basis == "unknown" and n.protein is None


def test_native_fresh_scope_and_exact_query_are_required():
    good = "https://www.ozon.ru/search/?text=%D1%82%D0%B2%D0%BE%D1%80%D0%BE%D0%B3&miniapp=supermarket"
    assert fresh_search_path(good, "творог")
    assert fresh_search_path(good, "молоко") is None
    assert fresh_search_path(good.replace("&miniapp=supermarket", ""), "творог") is None
    assert fresh_search_path(good.replace("www.ozon.ru", "evil.invalid"), "творог") is None


def test_characteristic_rows_do_not_mix_grams_milliliters_or_kj_with_kcal():
    n = label_nutrition([("Белки, г/100 г", "17"), ("Жиры, г/100 г", "5"),
                        ("Энергетическая ценность, ккал/100 г", "125"),
                        ("Белки, г/100 мл", "3"), ("Клетчатка", "9"),
                        ("Энергетическая ценность, кДж/100 г", "525")])
    assert n.basis == "100g" and n.protein == 17 and n.fat == 5 and n.kcal == 125
    assert n.fiber is None
    n = label_nutrition([("Белки, г/100 г", "17"), ("Белки, г/100 мл", "3")], "ml")
    assert n.basis == "100ml" and n.protein == 3


def test_native_nutrition_widget_requires_subtitle_basis_not_package_weight():
    values = [{"label": "белки", "value": "17"}, {"label": "жиры", "value": "5"},
              {"label": "ккал", "value": "125"}, {"label": "кДж", "value": "525"}]
    data = widget_page(webNutritionInfo={"valuesSubtitle": "Пищевая ценность продукта в 100 г:", "values": values})
    n = widget_nutrition(data)
    assert n.basis == "100g" and n.kcal == 125 and n.protein == 17 and n.fiber is None
    for subtitle in ("Пищевая ценность продукта в 1 порции:", "Пищевая ценность", "1 порция (100 г)"):
        n = widget_nutrition(widget_page(webNutritionInfo={"valuesSubtitle": subtitle, "values": values}))
        assert n.basis == "unknown" and n.protein is None
    n = widget_nutrition(widget_page(webNutritionInfo={"valuesSubtitle": "На 100 мл:", "values": values}))
    assert n.basis == "100ml" and n.protein == 17


@pytest.mark.parametrize(('source', 'repeated', 'expected_basis'), [
    ('same_widget', '5', '100g'), ('same_widget', '6', 'unknown'),
    ('other_widget', '5', '100g'), ('other_widget', '6', 'unknown'),
    ('characteristics', '5', '100g'), ('characteristics', '6', 'unknown'),
    ('characteristic_cell', '5', '100g'), ('characteristic_cell', '6', 'unknown'),
    ('other_basis', '6', '100g'), ('no_basis', '6', '100g'),
    ('mixed_basis', '5', 'unknown'),
    ('same_widget', '5–6', 'unknown'),
])
def test_exact_nutrition_requires_agreement_for_the_same_basis(source, repeated, expected_basis):
    data = product_page()
    widgets = data['widgetStates']
    basis = 'На 100 г'
    values = [{'label': label, 'value': value} for label, value in
              [('ккал', '125'), ('белки', '17'), ('жиры', '5'), ('углеводы', '3')]]
    duplicate = {'label':'жиры', 'value':repeated}
    if source == 'same_widget':
        values.append(duplicate)
    elif source in {'characteristics', 'characteristic_cell'}:
        cell_values = [{'text':'5'}, {'text':repeated}] if source == 'characteristic_cell' else [{'text':repeated}]
        widgets['webShortCharacteristics-1'] = json.dumps({'characteristics':[
            {'title':{'content':'Жиры, г/100 г'}, 'values':cell_values},
        ]})
    else:
        alternate_basis = {'other_basis':'На 100 мл', 'no_basis':'Пищевая ценность',
                           'mixed_basis':'На 100 г / 100 мл'}.get(source, basis)
        widgets['webNutritionInfo-2'] = json.dumps({'valuesSubtitle':alternate_basis, 'values':[duplicate]})
    widgets['webNutritionInfo-1'] = json.dumps({'valuesSubtitle':basis, 'values':values})

    fields = parse_product_fields(data, '123456789')
    assert fields['name'] == 'Творог 5% 200 г'
    assert fields['nutrition'].basis == expected_basis
    assert fields['nutrition'].fat == (5 if expected_basis == '100g' else None)
    assert fields['nutrition'].protein == (17 if expected_basis == '100g' else None)
    assert parse_product(data, '123456789')['price'] == 129.99


def test_exact_nutrition_rejects_range_inside_free_text_characteristics():
    data = product_page()
    data['widgetStates']['webShortCharacteristics-1'] = json.dumps({'characteristics':[
        {'title':{'content':'Пищевая ценность на 100 г'},
         'values':[{'text':'Белки: 17–19 г; Жиры: 5 г; Углеводы: 3 г; 125 ккал'}]},
    ]})

    assert parse_product_fields(data, '123456789')['nutrition'].basis == 'unknown'
    assert parse_product(data, '123456789')['nutrition'].basis == '100g'


def test_exact_nutrition_does_not_complete_a_label_using_another_characteristic_widget():
    data = product_page()
    for index, (field, value) in enumerate([('Белки', '17'), ('Жиры', '5')], 1):
        data['widgetStates'][f'webShortCharacteristics-{index}'] = json.dumps({'characteristics':[
            {'title':{'content':f'{field}, г/100 г'}, 'values':[{'text':value}]},
        ]})

    exact = parse_product_fields(data, '123456789')['nutrition']
    legacy = parse_product(data, '123456789')['nutrition']
    assert exact.basis == legacy.basis == '100g' and exact.protein == legacy.protein == 17
    assert exact.fat is None and legacy.fat == 5


class Page:
    def __init__(self, state):
        self.state = state
        self.visits = []

    async def goto(self, url, **kwargs):
        self.visits.append(url)

    async def evaluate(self, script, *args):
        assert script == READ_STATE and not args
        return self.state


class Transport:
    def __init__(self, page):
        self.p, self.locks = page, {}

    async def page(self, source):
        assert source == "ozon_fresh"
        return self.p


@pytest.mark.asyncio
async def test_live_browser_block_is_not_reported_as_login_or_availability():
    page = Page({"blocked": True, "freshInput": False, "manualCheck": False, "private": "should-not-leak"})
    provider = OzonFresh(Transport(page))
    result = await provider.search(SearchRequest(query="творог"))
    again = await provider.search(SearchRequest(query="молоко"))
    assert len(page.visits) == 2  # Every search checks the current page again.
    assert result.status == again.status == "network_blocked" and not result.offers
    assert "should-not-leak" not in result.model_dump_json()
    assert "повторная авторизация не запрашивается" in result.message


@pytest.mark.asyncio
async def test_generic_marketplace_cannot_masquerade_as_fresh():
    result = await OzonFresh(Transport(Page({"blocked": False, "freshInput": False}))).search(SearchRequest(query="творог"))
    assert result.status == "partial" and not result.offers
    assert "маркетплейс" in result.message


@pytest.mark.asyncio
async def test_native_catalog_availability_without_address_contract_stays_unconfirmed(monkeypatch):
    class Field:
        async def fill(self, query):
            self.query = query

        async def press(self, key):
            assert key == "Enter"

    class SearchPage(Page):
        url = "https://www.ozon.ru/search/?text=%D1%82%D0%B2%D0%BE%D1%80%D0%BE%D0%B3&miniapp=supermarket"

        def get_by_placeholder(self, value, **kwargs):
            assert value == "Найти с быстрой доставкой"
            return Field()

        async def wait_for_url(self, predicate, **kwargs):
            assert predicate(self.url)

    page = SearchPage({"freshInput": True})
    provider = OzonFresh(Transport(page))

    async def page_json(page, path):
        if path.startswith("/product/"):
            return product_page()  # Explicit native isAvailable=True is insufficient.
        return widget_page(tileGridDesktop={"items": [
            {"sku": 123456789, "id": "name", "text": "Творог 5% 200 г"}]})

    monkeypatch.setattr(provider, "_page_json", page_json)
    req = SearchRequest(query="творог")
    result = await provider.search(req)
    assert len(result.offers) == 1 and result.status == "partial" and result.truncated
    offer = result.offers[0]
    assert offer.price_rub == 129.99 and offer.unit_price == 649.95
    assert offer.availability == "unknown" and offer.stock is None
    assert not offer.delivery_address_verified and not offer.store_context_verified
    assert offer.delivery_fee_rub is None and offer.minimum_order_rub is None
    assert access_group(offer, req) == "catalog_only"
    assert access_group(offer, req.model_copy(update={"catalog_only": False})) == "delivery_unconfirmed"
