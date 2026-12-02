"""Validated, fresh, hidden-web observations supplied by the chat agent.

This module never opens a browser or calls a model. It only joins catalog
observations into a comparison after checking query, time, host and location.
"""
from pydantic import ValidationError

from .catalog_results import CatalogObservation, validate_catalog
from .models import SourceResult


def validate_background_batch(observations, request, registry):
    if not isinstance(observations, list) or not 1 <= len(observations) <= 20:
        raise ValueError("Нужно от 1 до 20 наблюдений одного магазина/сети.")
    try:
        parsed = [CatalogObservation.model_validate(row) for row in observations]
    except ValidationError:
        raise ValueError("Неверная схема каталога; не передавайте аккаунтные данные или секреты.") from None
    source = parsed[0].source
    info = next((row for row in registry if row['id'] == source), {})
    if not info.get('background_web_supported') or any(row.source != source for row in parsed):
        raise ValueError("Источник не разрешён для скрытого веб-чтения или смешаны разные сети.")
    results, contexts = [], set()
    for observation in parsed:
        context = (observation.scope, observation.selected_store.id if observation.selected_store else observation.selected_address)
        if context in contexts:
            raise ValueError("Повторный контекст каталога в одном пакете.")
        contexts.add(context)
        result = validate_catalog(observation, request)
        for offer in result.offers:
            offer.catalog_product_id = offer.id
            if offer.store:
                offer.id = f'{offer.store.id}:{offer.id}'
        results.append(result)
    return SourceResult(source=source, status='partial', read_method='agent_browser',
        offers=[offer for result in results for offer in result.offers],
        stores=[store for result in results for store in result.stores],
        observed_at=min(result.observed_at for result in results),
        truncated=any(result.truncated for result in results),
        message='Свежий каталог прочитан агентом в скрытой вкладке. Наличие, оформление и доставка не проверялись. Это чтение через чат, не автономный HTTP-коннектор.',
        browser_evidence={'hidden_web': True, 'contexts': [dict(result.browser_evidence,
            selected_store=parsed[i].selected_store.model_dump() if parsed[i].selected_store else None)
            for i,result in enumerate(results)]})
