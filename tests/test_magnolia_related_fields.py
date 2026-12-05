import httpx
import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.magnolia import BASE
from tests.test_magnolia_category import (ANCESTRY, CATEGORY, CATEGORY_TITLE, PARENT_CATEGORY,
                                         category_api, category_page, continue_category, stored_prices)
from tests.test_magnolia_category_plan import submit_magnolia_plan
from tests.test_magnolia_fields import (FIRST, PHOTO_PATH, SECOND, FieldSource, cursor_position,
                                       install_source, new_engine, pass_prices, submit_fields)
from tests.test_product_media import png


CHANGED_PREVIEW = '/upload/iblock/test/changed-101.png'
LARGE_PHOTO_PATH = '/upload/iblock/test/milk-101-large.png'


class RelatedCategorySource(FieldSource):
    def __init__(self, preview='same', detail_photo=PHOTO_PATH, partial_label=False):
        super().__init__()
        self.preview = preview
        self.detail_photo = detail_photo
        self.partial_label = partial_label
        self.detail_missing = False

    def handle(self, request):
        path = request.url.path
        if path in {PARENT_CATEGORY, CATEGORY}:
            assert request.url.host == 'shop.mgnl.ru' and request.method == 'GET'
            assert not request.url.query
            self.calls.append((request.method, path))
            parent = path == PARENT_CATEGORY
            ids = (FIRST, SECOND) if not parent and self.preview == 'shared' else (FIRST,)
            gallery = CHANGED_PREVIEW if not parent and self.preview == 'changed' else PHOTO_PATH
            page = category_page(ids, price=91 if parent else 93, navigation='',
                                 count='1 товар' if len(ids) == 1 else '2 товара',
                                 title=ANCESTRY[1]['title'] if parent else CATEGORY_TITLE,
                                 native_id=393 if parent else 394)
            for sku in ids:
                href = f'<a class="m-card__title" href="/catalog/moloko_{sku}/">'
                preview = f'<img class="m-card__img" src="{gallery}" alt="Молоко {sku} 900 г">'
                page = page.replace(href, preview + href)
            return httpx.Response(200, headers={'Content-Type': 'text/html'}, text=page)
        if path == self.detail_photo and path != PHOTO_PATH:
            assert request.url.host == 'shop.mgnl.ru' and request.method == 'GET'
            self.calls.append((request.method, path))
            return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=png())
        reply = super().handle(request)
        if path == f'/catalog/moloko_{FIRST}/':
            if self.detail_missing:
                return httpx.Response(404)
            body = reply.text.replace('data-m-pdp-buy', 'data-m-pdp-buy class="is-out" data-max="0"')
            body = body.replace(f'src="{PHOTO_PATH}"', f'src="{self.detail_photo}"')
            if self.partial_label:
                body = body.replace('<span class="m-nutri__value">5 г</span>'
                                    '<span class="m-nutri__label">углеводы</span>', '')
            return httpx.Response(200, headers={'Content-Type': 'text/html'}, text=body)
        return reply


async def category_ids(api):
    plan = await submit_magnolia_plan(api, [PARENT_CATEGORY, CATEGORY])
    assert plan['status'] == 'categories_queued'
    return {entry['path']: entry['queue_id'] for entry in plan['categories']}


async def read_catalogue(api, engine, queue_id):
    await continue_category(api, engine.catalog_queue.get(queue_id))
    saved = engine.catalog_queue.get(queue_id)
    assert saved['status'] == 'complete'
    return saved


async def pass_for(api, path):
    reply = (await api.get('/api/catalog-progress', params={'magnolia_store_id':'9'})).raise_for_status().json()
    return next(row for row in reply['passes'] if row['published_category']['path'] == path)


def saved_pass(engine, queue_row):
    state = queue_row['state']
    return CatalogProgress(engine.transport.runtime).saved_magnolia_category(
        '9', state['query'], state['magnolia_category']['path'])


@pytest.mark.asyncio
@pytest.mark.parametrize('partial_label', [False, True])
@pytest.mark.parametrize(('donor_path', 'target_first', 'detail_photo'), [
    (PARENT_CATEGORY, False, LARGE_PHOTO_PATH), (CATEGORY, True, PHOTO_PATH),
], ids=['parent-to-new-child-large-photo', 'child-to-existing-parent'])
async def test_magnolia_related_field_coverage_reuses_without_writing_target(tmp_path, monkeypatch,
                                                                         donor_path, target_first, detail_photo,
                                                                         partial_label):
    source = RelatedCategorySource(detail_photo=detail_photo, partial_label=partial_label)
    install_source(monkeypatch, source)
    engine = await new_engine(tmp_path, source)
    target_path = CATEGORY if donor_path == PARENT_CATEGORY else PARENT_CATEGORY
    try:
        async with category_api(engine) as api:
            ids = await category_ids(api)
            if target_first:
                target = await read_catalogue(api, engine, ids[target_path])
            donor = await read_catalogue(api, engine, ids[donor_path])
            donor_audit = await submit_fields(api, donor['id'])
            assert donor_audit['field_coverage']['availability']['confirmed'] == 1
            assert source.details == [f'/catalog/moloko_{FIRST}/'] and source.photos == [detail_photo]
            if not target_first:
                target = await read_catalogue(api, engine, ids[target_path])

            donor_saved = saved_pass(engine, donor)
            target_saved = saved_pass(engine, target)
            anchor = target_saved['variant_anchors'][FIRST]
            assert anchor == donor_saved['variant_anchors'][FIRST]
            assert anchor['photo_urls'] == [BASE + PHOTO_PATH]
            verified_photo = donor_saved['sku_fields'][FIRST]['photo']
            assert verified_photo['state'] == 'working' and verified_photo['url'] == BASE + detail_photo
            assert target_saved['sku_fields'] == {}
            original_prices, original_passes = stored_prices(engine), pass_prices(engine)
            original_positions = {row['id']: cursor_position(row) for row in (donor, target)}
            original_calls = list(source.calls)

            readback = await pass_for(api, target_path)
            audit = await submit_fields(api, target['id'], max_requests=1)
            assert audit['status'] == 'field_audit_complete' and audit['request_budget']['used'] == 0
            for view in (readback, audit):
                coverage = view['field_coverage']
                assert coverage['price'] == coverage['exact_name'] == coverage['working_photo'] == {
                    'confirmed': 1, 'total': 1}
                assert coverage['nutrition'] == {'confirmed': int(not partial_label), 'total': 1,
                                                 'bases': {'100g': int(not partial_label), '100ml': 0}}
                assert coverage['availability'] == {'confirmed': 0, 'total': 1}
                fields = view['field_audit']
                assert fields['reused_photos'] == 1
                assert fields['reused_nutrition'] == int(not partial_label)
                assert fields['reused_partial_nutrition'] == int(partial_label)
                assert fields['nutrition_labels']['missing_fields_in_partial'] == ({'carbs': 1} if partial_label else {})
                assert fields['details_verified'] == fields['pending'] == 0

            assert source.calls == original_calls
            assert stored_prices(engine) == original_prices and pass_prices(engine) == original_passes
            assert saved_pass(engine, donor)['sku_fields'] == donor_saved['sku_fields']
            assert saved_pass(engine, target)['sku_fields'] == {}
            assert {key: cursor_position(engine.catalog_queue.get(key))
                    for key in original_positions} == original_positions
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('partial_label', [False, True])
async def test_magnolia_new_missing_card_revokes_borrowed_label(tmp_path, monkeypatch, partial_label):
    source = RelatedCategorySource(preview='changed', partial_label=partial_label)
    install_source(monkeypatch, source)
    engine = await new_engine(tmp_path, source)
    try:
        async with category_api(engine) as api:
            ids = await category_ids(api)
            donor = await read_catalogue(api, engine, ids[PARENT_CATEGORY])
            target = await read_catalogue(api, engine, ids[CATEGORY])
            await submit_fields(api, donor['id'])
            before = await pass_for(api, CATEGORY)
            assert before['field_audit']['reused_nutrition'] == int(not partial_label)
            assert before['field_audit']['reused_partial_nutrition'] == int(partial_label)
            assert before['field_audit']['reused_photos'] == 0

            source.detail_missing = True
            current = await submit_fields(api, target['id'])
            assert current['field_audit']['reused_nutrition'] == 0
            assert current['field_coverage']['nutrition']['confirmed'] == 0
            after = await pass_for(api, CATEGORY)
            assert after['field_audit']['reused_nutrition'] == after['field_audit']['reused_partial_nutrition'] == 0
            assert after['field_audit']['detail_failures'] == {'not_found': 1}
            assert after['field_coverage']['price'] == before['field_coverage']['price']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['changed', 'shared', 'expired'])
async def test_magnolia_related_field_coverage_rejects_unproven_photo(tmp_path, monkeypatch, fault):
    source = RelatedCategorySource(preview=fault)
    install_source(monkeypatch, source)
    engine = await new_engine(tmp_path, source)
    try:
        async with category_api(engine) as api:
            ids = await category_ids(api)
            donor = await read_catalogue(api, engine, ids[PARENT_CATEGORY])
            target = await read_catalogue(api, engine, ids[CATEGORY])
            target_anchors = saved_pass(engine, target)['variant_anchors']
            if fault == 'changed':
                assert target_anchors[FIRST]['photo_urls'] == [BASE + CHANGED_PREVIEW]
            if fault == 'shared':
                assert target_anchors[FIRST]['photo_urls'] == target_anchors[SECOND]['photo_urls'] == [BASE + PHOTO_PATH]
            direct = await submit_fields(api, donor['id'])
            assert direct['field_coverage']['working_photo']['confirmed'] == 1
            if fault == 'expired':
                fresh = await pass_for(api, CATEGORY)
                assert fresh['field_audit']['reused_photos'] == 1
                monkeypatch.setattr('grocery.magnolia_field_store.FIELD_MAX_AGE', 0)
            calls = list(source.calls)
            readback = await pass_for(api, CATEGORY)
            assert readback['field_coverage']['working_photo']['confirmed'] == 0
            assert readback['field_audit']['reused_photos'] == 0
            assert readback['field_audit']['pending'] >= 1
            if fault == 'expired':
                assert readback['field_coverage']['nutrition']['confirmed'] == 0
                assert readback['field_audit']['reused_nutrition'] == 0
            assert source.calls == calls and saved_pass(engine, target)['sku_fields'] == {}
    finally:
        await engine.transport.close()
