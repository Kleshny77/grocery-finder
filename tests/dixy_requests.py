from grocery.models import SearchRequest


def dixy_search_request(*, location=None, **kwargs):
    if location is None:
        location = {'address':'Москва, Контрольная улица, 9','latitude':55.8,'longitude':37.75,'radius_m':3000}
    return SearchRequest(location=location,**kwargs)
