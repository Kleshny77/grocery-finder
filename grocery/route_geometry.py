"""Use the router's walking geometry for the online and portable route maps."""
import math
from urllib.parse import urlencode

import httpx

from .walking import FOOT_ROUTER

MAX_APPROACH_METRES = 150


def walking_snap_distances(reply, size):
    """How far the router moved each point to the pedestrian network."""
    distances = [None] * size
    for key in ('sources', 'destinations'):
        points = reply.get(key)
        if not isinstance(points, list) or len(points) != size:
            continue
        for i, point in enumerate(points):
            if not isinstance(point,dict):
                continue
            metres = point.get('distance')
            if type(metres) in (float, int) and math.isfinite(metres) and metres >= 0:
                distances[i] = max(distances[i] or 0, metres)
    return distances


def walking_coordinates(nodes):
    return ';'.join(f"{n['longitude']},{n['latitude']}" for n in nodes)


def navigation_link(nodes):
    points = '~'.join(f"{n['latitude']},{n['longitude']}" for n in nodes)
    return 'https://yandex.ru/maps/?' + urlencode({'mode':'routes','rtt':'pd','rtext':points})


def route_diagram(points, stops):
    dimension=(480,196)
    position=points+stops
    latitude=sum(y for _,y in position)/len(position)
    aspect=math.cos(math.radians(latitude))
    west,east=min(x*aspect for x,_ in position),max(x*aspect for x,_ in position)
    south,north=min(y for _,y in position),max(y for _,y in position)
    scale=min((dimension[0]-44)/max(east-west,1e-6),(dimension[1]-44)/max(north-south,1e-6))
    def project(p):
        x,y=p
        return [round(dimension[0]/2+(x*aspect-(west+east)/2)*scale,1),
                round(dimension[1]/2+((south+north)/2-y)*scale,1)]
    return {'size':dimension,'path':[project(p) for p in points],
            'stops':[project(p) for p in stops]}


async def walking_geometry(client, nodes):
    try:
        response = await client.get(FOOT_ROUTER+'/route/v1/foot/'+walking_coordinates(nodes),
                                    params={'overview':'full','geometries':'geojson'},timeout=8)
        route = response.raise_for_status().json()
        if route.get('code') != 'Ok' or len(route.get('waypoints',[])) != len(nodes):
            return None
        if any(waypoint.get('distance',float('inf')) > MAX_APPROACH_METRES for waypoint in route['waypoints']):
            return None
        geometry = route['routes'][0]['geometry']
        points = geometry['coordinates']
        if geometry['type'] != 'LineString' or not 2 <= len(points) <= 12000:
            return None
        if not all(len(point)==2 and all(isinstance(value,(int,float)) and math.isfinite(value) for value in point)
                   for point in points):
            return None
        stops=[[n['longitude'],n['latitude']] for n in nodes]
        return route_diagram(points,stops)
    except (httpx.HTTPError,ValueError,TypeError,KeyError,IndexError):
        return None
