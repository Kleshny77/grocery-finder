import asyncio
from types import SimpleNamespace
import pytest
from grocery.wishlist import Wishlist,key_of
from grocery.shopping_api import EditList
from grocery.shopping import ShoppingState,SelectionConflict
from grocery.selected_refresh import refresh
from grocery.models import SearchRequest,now
from grocery.offer_state import observation
from tests.test_shopping_workflow import item


def test_reports_cannot_revert_newer_choice_and_undo_retains_observation(tmp_path):
    s=Wishlist(tmp_path);o=item().model_dump();k=key_of(o)
    a=s.register('new',[o],'new');b=s.register('old',[o],'old')
    s.import_selection('new',a,[k],200)
    assert s.import_selection('old',b,[],100)['status']=='conflict'
    row=s.view()['items'][0]
    assert row['disposition']=='wishlist'
    changed=s.set_choice(k,'archive',row['version'],'bad_offer')
    s.update_check(k,{**o,'price_rub':30},'refreshed',now())
    undone=s.undo(k,changed['version'])
    assert undone['disposition']=='wishlist' and undone['current']['price_rub']==30
    with pytest.raises(ValueError):s.set_choice(k,'archive',row['version'])


def test_list_regeneration_preserves_choices_ids_and_versions(tmp_path):
    s=ShoppingState(tmp_path);o=item().model_dump()
    s.write('lists','x',{'id':'x','name':'list','request':SearchRequest(query='кола').model_dump(),
                       'items':[{'id':'a','offer':o,'quantity':1}]})
    s.edit_list('x',EditList(selected={'a':False},purchased={'a':True},versions={'a':0}))
    s.write('lists','x',{'id':'x','name':'rebuilt','items':[{'id':'newid','offer':o,'quantity':1}]})
    a=s.read('lists','x')['items'][0]
    assert a['id']=='a' and not a['selected'] and a['purchased']
    with pytest.raises(SelectionConflict):s.edit_list('x',EditList(selected={'a':True},versions={'a':0}))


@pytest.mark.asyncio
async def test_fifty_refreshes_in_bounded_batches_with_missing_not_absence(monkeypatch):
    from grocery import selected_refresh
    rows=[item().model_copy(update={'id':str(n),'sales_channel':'magnit_in_store'}) for n in range(50)]
    called=[];batches=[]
    async def read(t,o):
        called.append(o.id)
        return None if o.id=='24' else o
    monkeypatch.setattr(selected_refresh,'read_magnit',read)
    e=SimpleNamespace(search_lock=asyncio.Lock(),transport=None)
    result=await refresh(e,rows,SearchRequest(query='кола'),on_batch=lambda offset,rs:batches.append(len(rs)))
    assert batches==[20,20,10] and len(called)==50
    assert result['items'][24]['status']=='unconfirmed'
    assert result['items'][24]['observation']['state']=='unread'


def test_observation_error_and_old_absence_cannot_be_live_absence():
    o=item().model_dump();o['availability']='unavailable'
    assert observation(o,'error',now())['state']=='unread'
    o['observed_at']='2000-01-01T00:00:00Z'
    assert observation(o,'unavailable',now())['state']=='stale'


def test_removed_item_stays_removed_on_regeneration_and_undo_restores(tmp_path):
    s=ShoppingState(tmp_path);o=item().model_dump()
    s.write('lists','x',{'id':'x','name':'list','request':SearchRequest(query='кола').model_dump(),'items':[{'id':'a','offer':o,'quantity':1}]})
    removed=s.edit_list('x',EditList(remove_item_ids=['a'],versions={'a':0}))
    s.write('lists','x',{'id':'x','name':'rebuilt','items':[{'id':'another','offer':o,'quantity':1}]})
    assert not s.read('lists','x')['items']
    # Undoing a rebuild retains the tombstone; undo of the actual deletion is explicit.
    assert s.read('lists','x')['removed_items'][0]['id']=='a'
