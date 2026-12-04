"""Discover candidates from the published navigation before verifying each address feed."""
import re
import time

from .budget import current_budget
from .catalog_progress import card_observed_time
from .models import Store
from .normalize import clean
from .perekrestok import API
from .perekrestok_progress import SOURCE, category_access_pause, catalog_read_failure
from .progress import current_job_id


MENU_REQUESTS = 5


def menu_from_report(report, store_id):
    observed_at = card_observed_time(report.get('observed_at'))
    checked_at = card_observed_time(report.get('context_checked_at'))
    sap = report.get('selected_sap_id')
    branch_bound = report.get('tree_branch_verified')
    if (report.get('source')!=SOURCE or report.get('sales_channel')!='direct'
            or report.get('status')!='observed' or report.get('read_method')!='native_browser'
            or report.get('source_url')!=API+'catalog' or report.get('selected_store_verified') is not True
            or type(branch_bound) is not bool
            or report.get('scope')!=('selected_store_catalog_tree' if branch_bound else 'general_catalog_tree')
            or not isinstance(sap,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',sap)
            or observed_at is None or checked_at is None or not observed_at<=checked_at<=time.time()):
        raise ValueError('perekrestok_navigation_context_unverified')
    store = Store.model_validate(report.get('selected_store'))
    if (store.id!=store_id or not store.address or store.latitude is None or store.longitude is None):
        raise ValueError('perekrestok_navigation_branch_unverified')

    tree = report.get('tree')
    roots = (tree.get('categories') or tree.get('items')) if isinstance(tree,dict) else tree
    if not isinstance(roots,list) or not roots:
        raise ValueError('perekrestok_navigation_schema_unverified')
    leaves = {}
    stack = [(node,()) for node in reversed(roots)]
    while stack:
        node,path = stack.pop()
        category = node.get('category') if isinstance(node,dict) else None
        if not isinstance(category,dict):
            raise ValueError('perekrestok_navigation_schema_unverified')
        title = category.get('title') or category.get('name')
        children = node.get('children',[])
        category_id = str(category.get('id'))
        if (not isinstance(title,str) or not clean(title) or not isinstance(children,list)
                or not re.fullmatch(r'[1-9][0-9]{0,11}',category_id)):
            raise ValueError('perekrestok_navigation_schema_unverified')
        path = (*path,clean(title))
        if children:
            stack.extend((child,path) for child in reversed(children))
        else:
            leaves.setdefault(category_id,{'category_id':int(category_id),'title':path[-1],'path':list(path)})
    if not leaves:
        raise ValueError('perekrestok_navigation_schema_unverified')
    return {'store':store.model_dump(include={'id','name','address','latitude','longitude'}),
            'selected_sap_id':sap,'observed_at':report['observed_at'],
            'navigation_scope':report['scope'],'menu_branch_verified':branch_bound,
            'categories':list(leaves.values()),'full_assortment_verified':False}


async def discover_categories(engine, plan, budget_seconds):
    from .perekrestok_catalog import inspect_catalog, source_enabled

    result = {'source':SOURCE,'store_id':plan.store_id,'full_assortment_verified':False}
    if not source_enabled():
        return result | {'status':'excluded_channel'}
    async with engine.search_lock:
        queue = engine.catalog_queue
        job_id = current_job_id.get()
        if (previous := queue.perekrestok_menu_receipt(plan.store_id,job_id)) is not None:
            return result | {'status':'categories_queued','new_candidates':previous,
                             'menu':queue.perekrestok_menu_progress(plan.store_id)}
        pause = category_access_pause(engine,plan.store_id)
        if pause>time.time():
            return result | {'status':'backoff','retry_after':pause}
        if (budget := current_budget.get()) and budget.remaining()<MENU_REQUESTS:
            return result | {'status':'request_budget'}
        report = await inspect_catalog(engine.transport,plan.store_id,max_requests=MENU_REQUESTS,
                                       budget_seconds=min(60,budget_seconds))
        if report.get('status')!='observed':
            return result | catalog_read_failure(engine,plan.store_id,report)
        try:
            menu = menu_from_report(report,plan.store_id)
            queued = queue.register_perekrestok_menu(menu,job_id=job_id)
        except ValueError as error:
            reason = str(error)
            if reason not in {'perekrestok_navigation_context_unverified','perekrestok_navigation_branch_unverified',
                              'perekrestok_navigation_schema_unverified','perekrestok_navigation_conflict'}:
                reason = 'context_unverified'
            return result | {'status':reason}
        return result | {'status':'categories_queued','new_candidates':queued,
                         'menu':queue.perekrestok_menu_progress(plan.store_id)}
