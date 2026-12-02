import math
import pytest
from grocery.models import SearchRequest
from grocery.normalize import radius_bounds
from grocery.providers import Magnit, Vkusvill
from grocery.x5 import PyaterochkaScoped


def circle_points(lat,lon,radius):
    lat,lon=map(math.radians,(lat,lon));d=radius/6371000
    for deg in range(0,360,15):
        bearing=math.radians(deg)
        y=math.asin(math.sin(lat)*math.cos(d)+math.cos(lat)*math.sin(d)*math.cos(bearing))
        x=lon+math.atan2(math.sin(bearing)*math.sin(d)*math.cos(lat),math.cos(d)-math.sin(lat)*math.sin(y))
        yield math.degrees(y),math.degrees(x)

@pytest.mark.parametrize('radius',[1000,3000,20000])
def test_query_rectangle_contains_entire_circle(radius):
    n,s,w,e=radius_bounds(55.807946,37.770277,radius)
    assert all(s<=lat<=n and w<=lon<=e for lat,lon in circle_points(55.807946,37.770277,radius))

@pytest.mark.asyncio
async def test_x5_asks_for_expanded_radius():
    class Reader(PyaterochkaScoped):
        async def get(self,url,**params):return params
    req=SearchRequest(query='кола');p=await Reader(None).store_payload(req)
    assert p['left_longitude']<req.location.longitude-.04
    assert p['top_latitude']>req.location.latitude+.025

@pytest.mark.asyncio
async def test_magnit_reads_next_store_page_and_uses_requested_radius():
    class Reader(Magnit):
        calls=[]
        async def post(self,path,body):
            self.calls.append(body)
            offset=body['pagination']['offset']
            return {'items':[{'id':i} for i in range(offset,min(offset+100,101))],'pagination':{'totalCount':101}}
    p=Reader(None);rows,limited=await p.store_payload(SearchRequest(query='кола'))
    assert len(rows)==101 and not limited
    assert [c['pagination']['offset'] for c in p.calls]==[0,100]
    assert p.calls[0]['filters']['geo']['leftTopPoint']['longitude']<37.770277-.04

@pytest.mark.asyncio
async def test_vkusvill_locator_excludes_darkstores_and_not_yet_open():
    import json
    class Response:
        text='shopListItems='+json.dumps({str(i):dict(ID=str(i),LAT='55.80835',LON='37.76008',CITY='Москва',ADDRESS=address,WILL_OPEN=future) for i,address,future in [(1,'Амурская 1А к3',False),(2,'Даркстор Амурская 2',False),(3,'Амурская 5',True)]})+';'
        def raise_for_status(self):pass
    class HTTP:
        async def get(self,url):return Response()
    class Transport:http=HTTP()
    stores=await Vkusvill(Transport()).local_stores(SearchRequest(query='творог'))
    assert [s.id for s in stores]==['1']
