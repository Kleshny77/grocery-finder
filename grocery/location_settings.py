"""Local search zones, with a public retail address for a clean checkout."""
import json
from pathlib import Path


SAMPLE_HOME = {
    'address': 'Москва, Щёлковское шоссе, 21А',
    'latitude': 55.807946,
    'longitude': 37.770277,
    'radius_m': 3000,
    'source': 'https://magnit.ru/shops',
}
SAMPLE_CENTRE = {
    'address': 'Москва, площадь Революции',
    'latitude': 55.7556,
    'longitude': 37.6182,
    'radius_m': 2000,
    'source': 'https://www.openstreetmap.org/',
}


def load_zones():
    path = Path(__file__).resolve().parents[1] / '.runtime' / 'location.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f'Некорректный формат зон: {path.name}')
    return {name: {**defaults, **data.get(name, {})}
            for name, defaults in (('home', SAMPLE_HOME), ('pokra', SAMPLE_CENTRE))}


ZONE_SETTINGS = load_zones()
