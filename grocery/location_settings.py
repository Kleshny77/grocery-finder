"""Local search zones, with public demo landmarks for a clean checkout."""
import json
from pathlib import Path


SAMPLE_HOME = {
    'address': 'Москва, метро ВДНХ',
    'latitude': 55.822,
    'longitude': 37.641,
    'radius_m': 3000,
    'source': 'https://www.openstreetmap.org/',
}
SAMPLE_CENTRE = {
    'address': 'Москва, метро Воробьёвы горы',
    'latitude': 55.71,
    'longitude': 37.559,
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
