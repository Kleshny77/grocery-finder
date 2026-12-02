"""Official branch schedules, with explicit age and no inference from chain hours."""
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
import re
from .models import now

DAYS=('monday','tuesday','wednesday','thursday','friday','saturday','sunday')

# Exact branch from the shopper's visit on 24 November.
ACCESS_REPORTS={
    ('magnit','372507'):{'status':'restricted','reported_on':'2026-11-24',
                        'note':'По визиту 24 ноября магазин за оградой ЖК. Зайти получилось, общедоступный вход не подтверждён.'},
}


def route_access(source,store):
    reported=ACCESS_REPORTS.get((source,str(store.get('id'))))
    if reported:
        return reported
    return {'status':'unknown','note':'Точка магазина. Вход не проверен.'}


def magnit_hours(row):
    values=[x.get('value') for x in row.get('timetableList',[]) if x.get('key')=='WORKING_TIMETABLE_TYPE_STORE']
    if len(values)!=1 or not isinstance(values[0],dict):return None
    data=values[0]
    return {'schedule':data,'observed_at':now(),'source_url':'https://magnit.ru/webgate/v1/stores-facade/search/detail','timezone':'Europe/Moscow'}


def dixy_hours(text):
    if str(text).strip().lower() != 'круглосуточно':
        return None
    return {'schedule':{'is24hOpen':True},'observed_at':now(),
            'source_url':'https://dixy.ru/ajax/stores-json.php','timezone':'Europe/Moscow'}


def winelab_hours(details):
    native=details.get('openingHours') or {}
    rows=native.get('weekDayOpeningList')
    if (str(details.get('timeZone'))!='3' or not isinstance(rows,list) or len(rows)!=7
            or native.get('specialDayOpeningList')):
        return None
    days=dict(zip(('Пн','Вт','Ср','Чт','Пт','Сб','Вс'),DAYS))
    week={}
    for row in rows:
        if not isinstance(row,dict):
            return None
        day=days.get(row.get('weekDay'))
        if day is None or day in week or not isinstance(row.get('closed'),bool):
            return None
        if row['closed']:
            week[day]={'isDayOff':True}
            continue
        opening=(row.get('openingTime') or {}).get('formattedHour')
        closing=(row.get('closingTime') or {}).get('formattedHour')
        if opening==closing or not all(isinstance(value,str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value)
                                       for value in (opening,closing)):
            return None
        week[day]={'isDayOff':False,'dailySchedule':{'openingTime':opening,'closingTime':closing}}
    return {'schedule':{'weeklySchedule':week},'observed_at':now(),
            'source_url':f'https://www.winelab.ru/stores/{details["name"]}/json','timezone':'Europe/Moscow'}


def opening_status(store,at=None):
    unknown={'opening_status':'unknown','opening_note':'Часы этого филиала не подтверждены'}
    value=store.get('opening_hours')
    if not value:return unknown
    try:
        at=at or datetime.now(timezone.utc)
        observed=datetime.fromisoformat(value['observed_at'].replace('Z','+00:00'))
        if not 0<=(at-observed).total_seconds()<=86400:return unknown
        local=at.astimezone(ZoneInfo(value['timezone']));schedule=value['schedule']
        if schedule.get('is24hOpen') is True:return {'opening_status':'open','opening_note':'Круглосуточно по свежему расписанию филиала'}
        week=schedule['weeklySchedule']
        def interval(day):
            entry=week[DAYS[day.weekday()]]
            if entry.get('isDayOff') is True:return None
            times=entry['dailySchedule'];start,end=times['openingTime'],times['closingTime']
            if not all(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',x) for x in (start,end)):raise ValueError()
            a=day.replace(hour=int(start[:2]),minute=int(start[3:]),second=0,microsecond=0)
            b=day.replace(hour=int(end[:2]),minute=int(end[3:]),second=0,microsecond=0)
            if b<=a:b+=timedelta(days=1)
            return a,b
        # Overnight shops can still be open under yesterday's schedule.
        for day in (local-timedelta(days=1),local):
            span=interval(day)
            if span and span[0]<=local<span[1]:return {'opening_status':'open','opening_note':'По расписанию открыто до '+span[1].strftime('%H:%M')+' МСК'}
        return {'opening_status':'closed','opening_note':'По текущему расписанию филиал закрыт'}
    except (KeyError,TypeError,ValueError):return unknown

async def refresh_route_hours(engine,data):
    """At most six branch metadata reads; never enumerate their products."""
    import asyncio
    from .providers import Magnit
    from .models import SearchRequest,Location
    from .ranking import normalized_address
    groups={}
    for x in data['items']:
        o=x['offer'];store=o.get('store') or {}
        if x.get('selected',True) and not x.get('purchased') and x.get('price_fresh') and o['source']=='magnit' and store.get('latitude') is not None and store.get('longitude') is not None:
            groups.setdefault(store['id'],store)
    if len(groups)>6:return
    for code,store in groups.items():
        try:
            request=SearchRequest(query='часы работы',location=Location(latitude=store['latitude'],longitude=store['longitude'],radius_m=100))
            rows,_=await asyncio.wait_for(Magnit(engine.transport).store_payload(request),5)
            found=[r for r in rows if str((r.get('externalId') or {}).get('storeCode'))==code and normalized_address(r.get('address'))==normalized_address(store['address'])]
            if len(found)==1:
                hours=magnit_hours(found[0])
                for x in data['items']:
                    o=x['offer']
                    if o['source']=='magnit' and (o.get('store') or {}).get('id')==code:o['store']['opening_hours']=hours
        except (Exception,):continue
