from grocery.models import SearchRequest


RETAIL_TEST_LOCATION = {
    'address': 'Москва, Контрольная улица, 9',
    'latitude': 55.8,
    'longitude': 37.75,
    'radius_m': 3000,
}


def retail_search_request(*, location=None, **kwargs):
    if location is None:
        location = RETAIL_TEST_LOCATION
    elif isinstance(location, dict):
        location = RETAIL_TEST_LOCATION | location
    return SearchRequest(location=location, **kwargs)
