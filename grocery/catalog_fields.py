"""Coverage counts for evidence attached to exact SKU keys in a catalog read."""

from collections.abc import Hashable, Iterable, Mapping
from typing import TypeVar


SkuKey = TypeVar('SkuKey', bound=Hashable)


def catalog_field_coverage(
    observed_skus: Iterable[SkuKey],
    *,
    reported_total: int | None = None,
    price: Iterable[SkuKey] | None = None,
    availability: Iterable[SkuKey] | None = None,
    nutrition: Mapping[SkuKey, str] | None = None,
    exact_name: Iterable[SkuKey] | None = None,
    working_photo: Iterable[SkuKey] | None = None,
) -> dict:
    """Use the publisher's total only for assortment and the read SKU set for fields."""
    observed = set(observed_skus)
    observed_count = len(observed)
    assortment_total = reported_total if type(reported_total) is int and reported_total >= observed_count else None
    nutrition_bases = {sku: basis for sku, basis in (nutrition or {}).items()
                       if sku in observed and basis in ('100g', '100ml')}
    confirmed = {
        'price': observed.intersection(price or ()),
        'availability': observed.intersection(availability or ()),
        'nutrition': set(nutrition_bases),
        'exact_name': observed.intersection(exact_name or ()),
        'working_photo': observed.intersection(working_photo or ()),
    }
    fields = {name: {'confirmed': len(skus), 'total': observed_count} for name, skus in confirmed.items()}
    fields['nutrition']['bases'] = {basis: sum(value == basis for value in nutrition_bases.values())
                                    for basis in ('100g', '100ml')}
    return {
        'assortment': {'confirmed': observed_count, 'total': assortment_total,
                       'total_basis': 'source_reported' if assortment_total is not None else 'unknown'},
        **fields,
        'complete_card': {'confirmed': len(set.intersection(*confirmed.values())), 'total': observed_count},
    }
