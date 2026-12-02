"""Explicit user-selected search areas. Coordinates are never guessed from text."""
from .models import Location

from .location_settings import ZONE_SETTINGS

ZONES = {key: Location.model_validate(value).model_dump() for key,value in ZONE_SETTINGS.items()}


def location_for(zone='home', radius_m=None):
    if zone not in ZONES: raise ValueError('Неизвестная зона')
    return Location.model_validate({**ZONES[zone], **({'radius_m': radius_m} if radius_m is not None else {})})
