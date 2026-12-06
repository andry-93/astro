#!/usr/bin/env python3
"""Astrodoc / Sotis agent.

Reads exactly one JSON object from stdin and writes exactly one JSON object to
stdout.  All file access is confined to ``astro-docs/`` next to this module.
"""

from __future__ import annotations

import hashlib
import html as html_module
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from datetime import date as date_type
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit, urlencode

import httpx
import lzstring
import swisseph as swe
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class AgentError(ValueError):
    """Expected, safe-to-display agent error."""


# ---------------------------------------------------------------------------
# Client names and folders
# ---------------------------------------------------------------------------

CYRILLIC = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'shch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
    'і': 'i', 'ї': 'yi', 'є': 'ye', 'ґ': 'g', 'ў': 'u',
}

SLUG_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
TIME_RE = re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$')
FINGERPRINT_RE = re.compile(r'^[a-f0-9]{64}$')


def client_slug(first_name: Any, last_name: Any) -> str:
    parts = []
    for name in (first_name, last_name):
        if not isinstance(name, str) or not name.strip():
            raise AgentError('Укажите имя и фамилию клиента.')
        lowered = name.lower()
        transliterated = ''.join(CYRILLIC.get(char, char) for char in lowered)
        decomposed = unicodedata.normalize('NFKD', transliterated)
        stripped = ''.join(char for char in decomposed if not unicodedata.combining(char))
        slug = re.sub(r'[^a-z0-9]+', '-', stripped).strip('-')
        if not slug:
            raise AgentError('Не удалось получить имя папки из имени клиента.')
        parts.append(slug)
    return '-'.join(parts)


def normalize_client_name(value: Any) -> str:
    text = str(value if value is not None else '').lower().replace('ё', 'е')
    text = re.sub(r'[^\w]+', ' ', text, flags=re.UNICODE)
    return text.strip()


def levenshtein_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i]
        for j in range(1, len(b) + 1):
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (0 if a[i - 1] == b[j - 1] else 1),
            ))
        previous = current
    return previous[len(b)]


def _read_client_name(directory: str) -> str | None:
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None
    for entry in entries:
        if entry.name.startswith('.') or entry.name == 'raw':
            continue
        if entry.is_dir():
            found = _read_client_name(entry.path)
            if found:
                return found
            continue
        if not entry.name.endswith('.md'):
            continue
        try:
            with open(entry.path, 'r', encoding='utf-8') as handle:
                head = handle.read(4000)
        except OSError:
            continue
        match = re.search(r'^client:\s*"?([^"\r\n]+)"?\s*$', head, re.MULTILINE)
        if match:
            return match.group(1).strip()
    return None


def list_clients(vault: str) -> list[dict[str, Any]]:
    root = os.path.join(vault, 'Clients')
    try:
        entries = sorted(os.scandir(root), key=lambda entry: entry.name)
    except FileNotFoundError:
        return []
    clients = []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith('.'):
            continue
        clients.append({'slug': entry.name, 'name': _read_client_name(entry.path)})
    clients.sort(key=lambda client: (client['name'] or client['slug']))
    return clients


def _similar_clients(clients: list[dict[str, Any]], first_name: Any, last_name: Any) -> list[dict[str, Any]]:
    normalized_first = normalize_client_name(first_name)
    normalized_last = normalize_client_name(last_name)
    if not normalized_first or not normalized_last:
        return []
    matches = []
    for client in clients:
        if not client.get('name'):
            continue
        tokens = normalize_client_name(client['name']).split(' ')
        first = tokens[0]
        rest = tokens[1:]
        if first != normalized_first or not rest:
            continue
        last = rest[-1]
        if last == normalized_last or (
            last[0] == normalized_last[0]
            and levenshtein_distance(last, normalized_last) <= 2
        ):
            matches.append(client)
    return matches


def resolve_client(vault: str, first_name: Any = None, last_name: Any = None,
                   requested_slug: Any = None) -> dict[str, Any]:
    clients = list_clients(vault)
    if requested_slug is not None and requested_slug != '':
        if not isinstance(requested_slug, str) or not SLUG_RE.match(requested_slug):
            raise AgentError('Некорректное имя папки клиента.')
        existing = next((client for client in clients if client['slug'] == requested_slug), None)
        if not existing:
            raise AgentError('Клиент с указанным именем папки не найден в базе.')
        return {**existing, 'isNew': False, 'similar': []}
    name = re.sub(r'\s+', ' ', f"{first_name or ''} {last_name or ''}").strip()
    slug = client_slug(first_name, last_name)
    by_slug = next((client for client in clients if client['slug'] == slug), None)
    if by_slug:
        return {'slug': slug, 'name': by_slug.get('name') or name, 'isNew': False, 'similar': []}
    normalized = normalize_client_name(name)
    by_name = [client for client in clients if client.get('name') and normalize_client_name(client['name']) == normalized]
    if len(by_name) == 1:
        return {**by_name[0], 'isNew': False, 'similar': []}
    if len(by_name) > 1:
        raise AgentError('В базе несколько клиентов с таким именем. Уточните, кого выбрать.')
    return {'slug': slug, 'name': name, 'isNew': True, 'similar': _similar_clients(clients, first_name, last_name)}


def _confirmation(client: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        'status': 'confirmation_required',
        'reason': reason,
        'client': client.get('name'),
        'candidates': [{'slug': item['slug'], 'name': item['name']} for item in client.get('similar', [])],
    }


# ---------------------------------------------------------------------------
# Dates, paths, fingerprints
# ---------------------------------------------------------------------------

def is_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value):
        return False
    try:
        parsed = date_type.fromisoformat(value)
    except ValueError:
        return False
    return parsed.isoformat() == value


def is_horary_time(value: Any) -> bool:
    return isinstance(value, str) and bool(TIME_RE.match(value))


def transit_paths(vault: str, slug: str, date: str) -> dict[str, str]:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise AgentError('Некорректное имя папки клиента.')
    if not is_iso_date(date):
        raise AgentError('Некорректная дата транзита.')
    client = os.path.join(vault, 'Clients', slug)
    prefix = os.path.join(client, 'raw', f'transits-{date}')
    return {
        'client': client,
        'snapshot': f'{prefix}.json',
        'intervals': f'{prefix}-intervals.json',
        'interpretations': f'{prefix}-interpretations.json',
        'note': os.path.join(client, 'Transits', f'{date}-Транзиты.md'),
    }


def horary_paths(vault: str, slug: str, date: str, time: str) -> dict[str, str]:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise AgentError('Некорректное имя папки клиента.')
    if not is_iso_date(date):
        raise AgentError('Некорректная дата хорара.')
    if not is_horary_time(time):
        raise AgentError('Некорректное время хорара.')
    stamp = f"{date}-{time[:5].replace(':', '')}"
    client = os.path.join(vault, 'Clients', slug)
    return {
        'client': client,
        'snapshot': os.path.join(client, 'raw', f'horary-{stamp}.json'),
        'note': os.path.join(client, 'Horror', f'{stamp}-Хорар.md'),
    }


def horary_decoding_paths(vault: str, slug: str, date: str, time: str) -> dict[str, str]:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise AgentError('Некорректное имя папки клиента.')
    if not is_iso_date(date):
        raise AgentError('Некорректная дата хорара.')
    if not is_horary_time(time):
        raise AgentError('Некорректное время хорара.')
    stamp = f"{date}-{time[:5].replace(':', '')}"
    client = os.path.join(vault, 'Clients', slug)
    return {
        'client': client,
        'source': os.path.join(client, 'Horror', f'{stamp}-Хорар.md'),
        'note': os.path.join(client, 'Horror', f'{stamp}-Расшифровка.md'),
    }


def _canonical(value: Any) -> Any:
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    if isinstance(value, dict):
        return {key: _canonical(value[key]) for key in sorted(value)}
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def request_fingerprint(value: Any) -> str:
    canonical = json.dumps(_canonical(value), ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _js_string(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _js_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return str(value)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class HttpResponse:
    __slots__ = ('status_code', 'text', 'headers')

    def __init__(self, status_code: int, text: str, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        return json.loads(self.text)


def _host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or 'сервис'
    except ValueError:
        return 'сервис'


def default_fetch(url: str, *, method: str = 'GET', headers: dict[str, str] | None = None,
                  json_body: Any = None, timeout: float = 30.0) -> HttpResponse:
    try:
        with httpx.Client(follow_redirects=False, timeout=timeout) as client:
            response = client.request(method, url, headers=headers, json=json_body)
    except httpx.HTTPError as exc:
        raise AgentError(f'Сетевая ошибка при запросе к {_host_of(url)}.') from exc
    return HttpResponse(response.status_code, response.text, dict(response.headers))


FetchImpl = Callable[..., HttpResponse]


def _fetch(fetch_impl: FetchImpl, url: str, **kwargs: Any) -> HttpResponse:
    return fetch_impl(url, **kwargs)


# ---------------------------------------------------------------------------
# Transit request / cache / rendering
# ---------------------------------------------------------------------------

def _url(link: str):
    if not isinstance(link, str) or not link.strip():
        raise AgentError('Некорректная ссылка Astrodoc.')
    try:
        url = urlsplit(link.strip())
    except ValueError as exc:
        raise AgentError('Некорректная ссылка Astrodoc.') from exc
    if (url.scheme != 'https' or url.hostname != 'astrodoc.pro'
            or url.path != '/transity-raschet/decoding'
            or url.port is not None or url.username or url.password):
        raise AgentError('Нужна ссылка на расшифровку транзитов Astrodoc.')
    return url


def request_from_link(link: str) -> dict[str, Any]:
    url = _url(link)
    encoded = parse_qs(url.query, keep_blank_values=True).get('r', [None])[0]
    if not encoded:
        raise AgentError('В ссылке отсутствуют исходные данные расчёта.')
    decoded = None
    try:
        decompressed = lzstring.LZString().decompressFromEncodedURIComponent(encoded)
        decoded = json.loads(decompressed or encoded)
    except Exception:
        try:
            decoded = json.loads(encoded)
        except Exception as exc:
            raise AgentError('Не удалось прочитать исходные данные из ссылки.') from exc
    request = decoded.get('request', decoded) if isinstance(decoded, dict) else decoded
    if not isinstance(request, dict) or not request.get('natal') or not request.get('transit'):
        raise AgentError('В ссылке нет данных рождения и транзита.')
    return request


def _local_iso(value: Any, tz_hours: float) -> str:
    text = str(value)
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AgentError('Некорректное время в ответе Astrodoc.') from exc
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt_timezone.utc).replace(tzinfo=None)
    return (moment + timedelta(hours=float(tz_hours))).strftime('%Y-%m-%dT%H:%M:%S')


def interval_request(snapshot: dict[str, Any]) -> dict[str, Any]:
    def build(source: dict[str, Any], include_name: bool) -> dict[str, Any]:
        local_time = _local_iso(source['datetime'], source['timezone'])
        result = {
            'date': local_time[:10],
            'time': local_time[11:19][:-3] if local_time[11:19].endswith(':00') else local_time[11:19],
            'place': source.get('place'),
        }
        if include_name:
            result['name'] = source.get('name') or ''
        result.update({
            'timezone': source.get('timezone'),
            'latitude': source.get('latitude'),
            'longitude': source.get('longitude'),
            'hsys': source.get('hsys'),
        })
        return result

    return {
        'natal': build(snapshot['data']['natal']['sourceData'], True),
        'transit': build(snapshot['data']['transit']['sourceData'], False),
    }


SIGNS_EN = ['Aries', 'Taurus', 'Gemini', 'Cancer', 'Leo', 'Virgo', 'Libra',
            'Scorpio', 'Sagittarius', 'Capricorn', 'Aquarius', 'Pisces']


def dictionary_request(snapshot: dict[str, Any]) -> dict[str, Any]:
    cusps = snapshot['data']['natal']['result']['houses']['houses']
    positions = snapshot['data']['transit']['result']['snapshot']
    if (not isinstance(cusps, list) or len(cusps) != 12
            or not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                       and math.isfinite(value) for value in cusps)):
        raise AgentError('Ответ Astrodoc не содержит корректных домов натальной карты.')
    items = []
    for planet in positions['transitingPlanets']:
        longitude = planet.get('longitude')
        if not isinstance(longitude, (int, float)) or isinstance(longitude, bool) \
                or not math.isfinite(longitude) or longitude < 0 or longitude >= 360:
            raise AgentError('Ответ Astrodoc содержит некорректную долготу планеты.')
        items.append({'category': 'planet-in-sign', 'planet': planet['name'],
                      'sign': SIGNS_EN[int(longitude // 30)]})
        house = -1
        for index, start in enumerate(cusps):
            end = cusps[(index + 1) % 12]
            inside = (start <= longitude < end) if start < end else (longitude >= start or longitude < end)
            if inside:
                house = index
                break
        if house < 0:
            raise AgentError('Не удалось определить дом планеты по ответу Astrodoc.')
        items.append({'category': 'planet-in-house', 'planet': planet['name'], 'house': house + 1})
    for aspect in positions.get('crossPlanetAspects', []):
        items.append({'category': 'planet-aspect', 'planetA': aspect['planetA'],
                      'aspect': aspect['aspectType'], 'planetB': aspect['planetB']})
    for aspect in positions.get('crossPlanetToCuspAspects', []):
        items.append({'category': 'house-aspect', 'planet': aspect['planet'],
                      'aspect': aspect['aspectType'], 'house': aspect['cusp']})
    unique = []
    seen = set()
    for item in items:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return {'chart': 'transit', 'items': unique}


def escape_text(value: Any) -> str:
    text = str(value)
    text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    text = re.sub(r'([\\`*_\[\]#])', lambda match: '\\' + match.group(1), text)
    return re.sub(r'\s+', ' ', text).strip()


TRANSIT_NAMES = {
    'Sun': 'Солнце', 'Moon': 'Луна', 'Mercury': 'Меркурий', 'Venus': 'Венера',
    'Mars': 'Марс', 'Jupiter': 'Юпитер', 'Saturn': 'Сатурн', 'Uranus': 'Уран',
    'Neptune': 'Нептун', 'Pluto': 'Плутон', 'Proserpina': 'Прозерпина',
    'Chiron': 'Хирон', 'Rahu': 'Раху', 'Ketu': 'Кету', 'Lilith': 'Лилит',
    'Selena': 'Селена', 'Fortuna': 'Парс Фортуны',
    'Aries': 'Овен', 'Taurus': 'Телец', 'Gemini': 'Близнецы', 'Cancer': 'Рак',
    'Leo': 'Лев', 'Virgo': 'Дева', 'Libra': 'Весы', 'Scorpio': 'Скорпион',
    'Sagittarius': 'Стрелец', 'Capricorn': 'Козерог', 'Aquarius': 'Водолей',
    'Pisces': 'Рыбы',
    'Conjunction': 'соединение', 'Opposition': 'оппозиция', 'Square': 'квадрат',
    'Trine': 'тригон', 'Sextile': 'секстиль', 'Quincunx': 'квиконс',
}


def _label(value: Any) -> str:
    translated = TRANSIT_NAMES.get(value, '—' if value is None else value)
    return escape_text(translated)


def _period_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if value is None:
        return '—'
    return str(value)


def render_transit_note(*, client: str, date: str, fingerprint: str,
                        snapshot: dict[str, Any], intervals: dict[str, Any],
                        interpretations: dict[str, Any]) -> str:
    def point(title: str, source: dict[str, Any]) -> str:
        local = _local_iso(source['datetime'], source['timezone']).replace('T', ' ')
        local = re.sub(r':00$', '', local)
        tz = source['timezone']
        utc = f'+{_js_number(tz)}' if tz >= 0 else _js_number(tz)
        place = source.get('place') or 'место не указано'
        return (f"- **{title}:** {escape_text(local)} (UTC{utc}); {escape_text(place)}; "
                f"координаты {escape_text(source.get('latitude'))}, {escape_text(source.get('longitude'))}; "
                f"дома: {escape_text(source.get('hsys'))}\n")

    transit = snapshot['data']['transit']['result']['snapshot']
    planets = ''.join(
        f"- **{_label(planet.get('name'))}** — "
        f"{_label(SIGNS_EN[int(planet['longitude'] // 30)])}, "
        f"{planet['longitude'] % 30:.2f}° (долгота {planet['longitude']:.2f}°)"
        f"{', ретроградная' if planet.get('isRetrograde') else ''}\n"
        for planet in transit['transitingPlanets']
    )
    aspect_rows = ''.join(
        [f"- {_label(aspect.get('planetA'))} — {_label(aspect.get('aspectType'))} — "
         f"{_label(aspect.get('planetB'))}; орбис {escape_text(aspect.get('orb'))}°\n"
         for aspect in transit.get('crossPlanetAspects', [])]
        + [f"- {_label(aspect.get('planet'))} — {_label(aspect.get('aspectType'))} — "
           f"куспид дома {escape_text(aspect.get('cusp'))}; орбис {escape_text(aspect.get('orb'))}°\n"
           for aspect in transit.get('crossPlanetToCuspAspects', [])]
    )
    periods = ''
    for cycle in intervals['data']['cycles']:
        target = _label(cycle['planetB']) if cycle.get('planetB') else f"дом {escape_text(cycle.get('cusp'))}"
        passes = ''.join(
            f"  - Вход: {escape_text(_period_value(pass_.get('enterOrb')))}; "
            f"точность: {escape_text(_period_value(pass_.get('exact')))}; "
            f"выход: {escape_text(_period_value(pass_.get('leaveOrb')))}\n"
            for pass_ in cycle.get('passes', [])
        )
        periods += (f"- **{_label(cycle.get('planetA') if cycle.get('planetA') is not None else cycle.get('planet'))}"
                    f" — {_label(cycle.get('aspectType'))} — {target}**\n{passes}")
    texts = ''
    for item in interpretations['data']['items']:
        first = item.get('planet')
        if first is None:
            first = item.get('planetA')
        parts = [first, item.get('aspect'), item.get('planetB'), item.get('sign'),
                 f"дом {item['house']}" if item.get('house') is not None else None]
        subject = ' — '.join(_label(part) for part in parts if part is not None)
        raw_text = item.get('text')
        if isinstance(raw_text, str) and raw_text.strip():
            paragraphs = '\n\n'.join(
                part for part in (escape_text(chunk) for chunk in re.split(r'\n\s*\n', raw_text))
                if part
            )
        else:
            paragraphs = 'Текст интерпретации не предоставлен.'
        texts += f"### {subject or escape_text(item.get('category'))}\n\n{paragraphs}\n\n"
    files = (f"- [Расчёт](../raw/transits-{date}.json)\n"
             f"- [Периоды](../raw/transits-{date}-intervals.json)\n"
             f"- [Интерпретации](../raw/transits-{date}-interpretations.json)\n")
    no_data = 'Нет данных.\n'
    return (
        f"---\ntype: transits\ndate: {_js_string(date)}\nclient: {_js_string(client)}\n"
        f"request_fingerprint: {_js_string(fingerprint)}\n---\n\n"
        f"# Транзиты на {escape_text(date)}\n\n"
        f"## Исходные данные\n\n"
        f"{point('Рождение', snapshot['data']['natal']['sourceData'])}"
        f"{point('Транзит', snapshot['data']['transit']['sourceData'])}\n"
        f"## Положения планет\n\n{planets or no_data}\n"
        f"## Аспекты\n\n{aspect_rows or no_data}\n"
        f"## Периоды\n\n{periods or no_data}\n"
        f"## Интерпретации\n\n{texts or no_data}\n"
        f"## Исходные ответы\n\n{files}"
    )


def _read_text(file: str) -> str | None:
    try:
        with open(file, 'r', encoding='utf-8') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _exists(file: str) -> bool:
    return os.path.exists(file)


def _write_text(file: str, text: str, *, exclusive: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    descriptor = os.open(file, flags, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        handle.write(text)


def _frontmatter(note: str) -> str | None:
    match = re.match(r'^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)', note)
    return match.group(1) if match else None


def _saved_fingerprint(note: str) -> str | None:
    frontmatter = _frontmatter(note)
    if frontmatter is None:
        return None
    return frontmatter_value(frontmatter, 'request_fingerprint')


def frontmatter_value(frontmatter: str | None, key: str) -> str:
    if not isinstance(frontmatter, str):
        return ''
    match = re.search(rf'^{re.escape(key)}:\s*(.*)$', frontmatter, re.MULTILINE)
    if not match:
        return ''
    raw = match.group(1).strip()
    if not raw:
        return ''
    if raw.startswith('"'):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return raw[1:-1]
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    return raw


def check_cache(files: dict[str, str], fingerprint: str) -> str:
    exists = [_exists(files[key]) for key in ('snapshot', 'intervals', 'interpretations')]
    if not any(exists):
        return 'note_exists' if _exists(files['note']) else 'missing'
    note = _read_text(files['note'])
    if note is None:
        return 'unknown'
    saved = _saved_fingerprint(note)
    if not saved:
        return 'unknown'
    return 'match' if saved == fingerprint else 'conflict'


def utc_offsets(time_zone: Any, date: Any, time: Any) -> list[int | float]:
    if not isinstance(time_zone, str) or not time_zone.strip():
        raise AgentError('Укажите часовой пояс.')
    if not is_iso_date(date) or not is_horary_time(time):
        raise AgentError('Для определения часового пояса нужны корректные дата и время.')
    try:
        zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise AgentError('Неизвестный часовой пояс.') from exc
    try:
        year, month, day = (int(part) for part in date.split('-'))
        hour, minute, *rest = (int(part) for part in time.split(':'))
        target = datetime(year, month, day, hour, minute, rest[0] if rest else 0)
    except ValueError as exc:
        raise AgentError('Для определения часового пояса нужны корректные дата и время.') from exc
    offsets = set()
    for hours in range(-48, 49, 6):
        instant = target + timedelta(hours=hours)
        local_wall = instant.replace(tzinfo=dt_timezone.utc).astimezone(zone).replace(tzinfo=None)
        offsets.add(int(round((local_wall - instant).total_seconds())))
    valid = []
    for offset in offsets:
        instant = target - timedelta(seconds=offset)
        local_wall = instant.replace(tzinfo=dt_timezone.utc).astimezone(zone).replace(tzinfo=None)
        if local_wall == target:
            hours = offset / 3600
            valid.append(int(hours) if float(hours).is_integer() else hours)
    return sorted(valid)


def search_localities(name: Any, fetch_impl: FetchImpl = default_fetch) -> list[dict[str, Any]]:
    if not isinstance(name, str) or len(name.strip()) < 3 or len(name) > 150:
        raise AgentError('Для поиска места укажите не менее трёх символов.')
    query = urlencode({'name': name.strip(), 'limit': '10'})
    response = _fetch(fetch_impl, f'https://astrodoc.pro/api/locality/search?{query}', timeout=30.0)
    if not response.ok:
        raise AgentError(f'Поиск места Astrodoc вернул HTTP {response.status_code}.')
    try:
        data = response.json()
    except (ValueError, TypeError) as exc:
        raise AgentError('Поиск места Astrodoc вернул некорректный JSON.') from exc
    if not isinstance(data, dict) or data.get('success') is not True or not isinstance(data.get('data'), list):
        raise AgentError('Поиск места Astrodoc не вернул список результатов.')

    def coordinate(value: Any) -> float | None:
        if value is None or value == '':
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    places = []
    for place in data['data']:
        country = place.get('country_data') or {}
        region = place.get('admin1_data') or {}
        places.append({
            'id': place.get('geonameid'),
            'name': place.get('asciiname_ru') or place.get('asciiname'),
            'country': country.get('name_ru') or country.get('name') or place.get('country') or '',
            'region': region.get('asciiname_ru') or region.get('asciiname') or '',
            'latitude': coordinate(place.get('latitude')),
            'longitude': coordinate(place.get('longitude')),
            'timeZone': place.get('time_zone') or None,
        })
    return places


ASTRO_ROUTES = {
    'snapshot': '/api/astro/transit/snapshot',
    'intervals': '/api/astro/transit/intervals',
    'interpretations': '/api/astro/dictionary/bulk',
}


def post_astro(endpoint: str, body: Any, fetch_impl: FetchImpl = default_fetch) -> str:
    if endpoint not in ASTRO_ROUTES:
        raise AgentError('Неизвестный запрос Astrodoc.')
    response = _fetch(
        fetch_impl,
        f"https://astrodoc.pro{ASTRO_ROUTES[endpoint]}",
        method='POST',
        headers={'content-type': 'application/json'},
        json_body=body,
        timeout=90.0,
    )
    if not response.ok:
        raise AgentError(f'Astrodoc вернул HTTP {response.status_code} для {endpoint}.')
    raw = response.text
    try:
        result = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise AgentError(f'Astrodoc вернул некорректный JSON для {endpoint}.') from exc
    if not isinstance(result, dict) or result.get('success') is not True or result.get('data') is None:
        raise AgentError(f'Astrodoc не подтвердил успешный результат для {endpoint}.')
    return raw


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_request(request: Any) -> None:
    for key, label in (('natal', 'рождения'), ('transit', 'транзита')):
        point = request.get(key) if isinstance(request, dict) else None
        if not isinstance(point, dict):
            raise AgentError(f'Укажите данные {label}.')
        if not is_iso_date(point.get('date')):
            raise AgentError(f'Укажите корректную дату {label} в формате YYYY-MM-DD.')
        if not is_horary_time(point.get('time')):
            raise AgentError(f'Укажите корректное время {label} в формате HH:mm.')
        if not _finite_number(point.get('latitude')) or not -90 <= point['latitude'] <= 90:
            raise AgentError(f'Укажите широту места {label}.')
        if not _finite_number(point.get('longitude')) or not -180 <= point['longitude'] <= 180:
            raise AgentError(f'Укажите долготу места {label}.')
        if not _finite_number(point.get('timezone')) or not -14 <= point['timezone'] <= 14:
            raise AgentError(f'Укажите смещение UTC для {label}.')
        if not isinstance(point.get('hsys'), str) or not point['hsys'].strip():
            raise AgentError(f'Укажите систему домов для {label}.')


def get_or_fetch_raw(file: str, fetch_raw: Callable[[], str]) -> dict[str, Any]:
    cached = _read_text(file)
    if cached is not None:
        return {'source': 'cache', 'value': json.loads(cached)}
    raw = fetch_raw()
    value = json.loads(raw)
    os.makedirs(os.path.dirname(file), mode=0o700, exist_ok=True)
    try:
        _write_text(file, raw, exclusive=True)
    except FileExistsError:
        return {'source': 'cache', 'value': json.loads(_read_text(file) or 'null')}
    return {'source': 'api', 'value': value}


def run_transit(input_data: dict[str, Any], *, vault: str,
                post: Callable[[str, Any], str] = post_astro) -> dict[str, Any]:
    if not isinstance(input_data, dict):
        raise AgentError('Укажите данные транзита.')
    request = request_from_link(input_data['link']) if input_data.get('link') else input_data.get('request')
    validate_request(request)
    client_spec = input_data.get('client') or {}
    client = resolve_client(vault, client_spec.get('firstName'), client_spec.get('lastName'), client_spec.get('slug'))
    if client['isNew'] and client['similar'] and input_data.get('confirmNewClient') is not True:
        return _confirmation(client, 'new_client')
    files = transit_paths(vault, client['slug'], request['transit']['date'])
    fingerprint = request_fingerprint(request)
    cache = check_cache(files, fingerprint)
    resume = False
    if cache == 'unknown' and input_data.get('cacheAction') == 'resume':
        if _exists(files['note']):
            return {'status': 'confirmation_required', 'reason': 'note_exists', 'files': files}
        resume = True
    conflict = cache in ('conflict', 'unknown', 'note_exists') and not resume
    if conflict and input_data.get('cacheAction') == 'use_existing':
        return {'status': 'existing', 'reason': cache, 'files': files}
    if conflict and input_data.get('cacheAction') != 'replace':
        return {'status': 'confirmation_required', 'reason': cache, 'files': files}

    os.makedirs(os.path.dirname(files['snapshot']), mode=0o700, exist_ok=True)
    os.makedirs(os.path.dirname(files['note']), mode=0o700, exist_ok=True)
    stage = tempfile.mkdtemp(prefix='.staging-', dir=files['client']) if conflict else None
    keys = ('snapshot', 'intervals', 'interpretations', 'note')
    working = ({key: os.path.join(stage, os.path.basename(files[key])) for key in keys}
               if stage else files)
    try:
        snapshot = get_or_fetch_raw(working['snapshot'], lambda: post('snapshot', request))
        intervals = get_or_fetch_raw(working['intervals'], lambda: post('intervals', interval_request(snapshot['value'])))
        interpretations = get_or_fetch_raw(
            working['interpretations'], lambda: post('interpretations', dictionary_request(snapshot['value'])))
        note = render_transit_note(
            client=client['name'], date=request['transit']['date'], fingerprint=fingerprint,
            snapshot=snapshot['value'], intervals=intervals['value'],
            interpretations=interpretations['value'])
        note_source = 'created'
        try:
            _write_text(working['note'], note, exclusive=not stage)
        except FileExistsError:
            note_source = 'existing'
        backup = None
        if stage:
            history = os.path.join(files['client'], '.history')
            os.makedirs(history, mode=0o700, exist_ok=True)
            backup = tempfile.mkdtemp(prefix=f"{request['transit']['date']}-", dir=history)
            for key in keys:
                try:
                    shutil.copyfile(files[key], os.path.join(backup, os.path.basename(files[key])))
                except FileNotFoundError:
                    pass
            for key in keys:
                os.replace(working[key], files[key])
            note_source = 'replaced'
        result = {
            'status': 'ok',
            'files': files,
            'sources': {
                'snapshot': snapshot['source'],
                'intervals': intervals['source'],
                'interpretations': interpretations['source'],
                'note': note_source,
            },
        }
        if backup:
            result['backup'] = backup
        return result
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


# ---------------------------------------------------------------------------
# Astronomy (pyswisseph) and Sotis parsing
# ---------------------------------------------------------------------------

HORARY_SIGNS = ['Овен', 'Телец', 'Близнецы', 'Рак', 'Лев', 'Дева', 'Весы',
                'Скорпион', 'Стрелец', 'Козерог', 'Водолей', 'Рыбы']
HORARY_PLANETS = {
    0: 'Солнце', 1: 'Луна', 2: 'Меркурий', 3: 'Венера', 4: 'Марс', 5: 'Юпитер',
    6: 'Сатурн', 7: 'Уран', 8: 'Нептун', 9: 'Плутон', 11: 'Раху', 12: 'Лилит',
    15: 'Хирон', 33: 'Кету', 34: 'Кету', 56: 'Селена', 57: 'Прозерпина',
}
HORARY_PLANET_ORDER = ['Солнце', 'Луна', 'Меркурий', 'Венера', 'Марс', 'Юпитер',
                       'Сатурн', 'Уран', 'Нептун', 'Плутон', 'Хирон', 'Раху',
                       'Кету', 'Лилит', 'Селена', 'Прозерпина']
HORARY_ASPECT_ORDER = ['Соединение', 'Оппозиция', 'Квадрат', 'Тригон', 'Секстиль', 'Квиконс']
HORARY_MAJOR_ANGLES = {0, 60, 90, 120, 180}
HORARY_CLASSICAL_PLANETS = {'Солнце', 'Луна', 'Меркурий', 'Венера', 'Марс', 'Юпитер', 'Сатурн'}
HORARY_SIGN_EXEMPT_VOC = {'Телец', 'Рак', 'Стрелец', 'Рыбы'}
HORARY_SPEED_PLANETS = {
    'Солнце': swe.SUN,
    'Луна': swe.MOON,
    'Меркурий': swe.MERCURY,
    'Венера': swe.VENUS,
    'Марс': swe.MARS,
    'Юпитер': swe.JUPITER,
    'Сатурн': swe.SATURN,
    'Уран': swe.URANUS,
    'Нептун': swe.NEPTUNE,
}
SWE_FLAGS = swe.FLG_MOSEPH | swe.FLG_SPEED


def round_number(value: Any, digits: int = 2) -> float:
    return round(float(value), digits)


def normalize_degrees(value: float) -> float:
    return ((value % 360) + 360) % 360


def horary_jd(chart: dict[str, Any]) -> float:
    if not is_iso_date(chart.get('date')) or not is_horary_time(chart.get('time')):
        raise AgentError('Для астрономического расчёта нужны дата и время хорара.')
    if not _finite_number(chart.get('timezone')):
        raise AgentError('Для астрономического расчёта нужен часовой пояс хорара.')
    year, month, day = (int(part) for part in chart['date'].split('-'))
    hour, minute, *rest = (int(part) for part in chart['time'].split(':'))
    second = rest[0] if rest else 0
    utc = datetime(year, month, day, hour, minute, second) - timedelta(hours=chart['timezone'])
    decimal_hour = utc.hour + utc.minute / 60 + utc.second / 3600 + utc.microsecond / 3_600_000_000
    return swe.julday(utc.year, utc.month, utc.day, decimal_hour, swe.GREG_CAL)


def compute_planet_speeds(chart: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jd = horary_jd(chart)
    speeds = {}
    for name, planet_id in HORARY_SPEED_PLANETS.items():
        values = swe.calc_ut(jd, planet_id, SWE_FLAGS)[0]
        speed = round_number(values[3], 4)
        speeds[name] = {
            'speed': speed,
            'motion': 'stationary' if abs(speed) < 0.005 else ('direct' if speed > 0 else 'retrograde'),
        }
    return speeds


def compute_regiomontanus_houses(chart: dict[str, Any]) -> dict[str, Any] | None:
    if not _finite_number(chart.get('latitude')) or not _finite_number(chart.get('longitude')):
        return None
    jd = horary_jd(chart)
    cusps, ascmc = swe.houses_ex(jd, chart['latitude'], chart['longitude'], b'R')
    houses = []
    for index, longitude in enumerate(cusps[:12]):
        longitude = normalize_degrees(longitude)
        houses.append({
            'house': index + 1,
            'longitude': round_number(longitude),
            'sign': HORARY_SIGNS[int(longitude // 30)],
            'degree': round_number(longitude % 30),
        })
    return {
        'housesSystem': 'Региомонтан',
        'ascendant': round_number(ascmc[0]),
        'midheaven': round_number(ascmc[1]),
        'houses': houses,
    }


def assess_moon_void_of_course(chart: dict[str, Any]) -> dict[str, Any] | None:
    planets = chart.get('planets') or []
    moon = next((planet for planet in planets if planet.get('name') == 'Луна'), None)
    if not moon:
        return None
    computed = None
    if not any(_finite_number(planet.get('speed')) for planet in planets):
        computed = compute_planet_speeds(chart)

    def speed_of(name: str) -> float:
        planet = next((item for item in planets if item.get('name') == name), None)
        if planet and _finite_number(planet.get('speed')):
            return planet['speed']
        if computed and name in computed:
            return computed[name]['speed']
        return 0.0

    applying = []
    for aspect in chart.get('aspects') or []:
        if aspect.get('direction') != '><' or aspect.get('angle') not in HORARY_MAJOR_ANGLES:
            continue
        other = aspect.get('planetB') if aspect.get('planetA') == 'Луна' else aspect.get('planetA')
        if ('Луна' in (aspect.get('planetA'), aspect.get('planetB'))
                and other in HORARY_CLASSICAL_PLANETS):
            applying.append((aspect, other))
    moon_speed = moon['speed'] if _finite_number(moon.get('speed')) else speed_of('Луна')
    details = []
    for aspect, other_name in applying:
        relative_speed = abs(moon_speed - speed_of(other_name))
        orb = aspect.get('orb')
        days_to_exact = round_number(orb / relative_speed, 2) if relative_speed > 1e-9 else None
        details.append({
            'type': aspect.get('type'),
            'angle': aspect.get('angle'),
            'planet': other_name,
            'orb': orb,
            'daysToExact': days_to_exact,
        })
    days_to_ingress = moon.get('daysToIngress') if _finite_number(moon.get('daysToIngress')) else None
    before_ingress = [
        item for item in details
        if item['daysToExact'] is not None
        and (days_to_ingress is None or item['daysToExact'] < days_to_ingress)
    ]
    sign_exempt = moon.get('sign') in HORARY_SIGN_EXEMPT_VOC
    void_of_course = not before_ingress
    return {
        'voidOfCourse': void_of_course,
        'signExempt': sign_exempt,
        'effective': void_of_course and not sign_exempt,
        'sign': moon.get('sign'),
        'daysToIngress': days_to_ingress,
        'applyingAspects': details,
    }


def decode_html_entities(value: Any) -> str:
    text = str(value)
    text = re.sub(r'&#x([0-9a-f]+);', lambda m: _code_point(int(m.group(1), 16)), text, flags=re.IGNORECASE)
    text = re.sub(r'&#(\d+);', lambda m: _code_point(int(m.group(1))), text)
    return html_module.unescape(text).replace('\xa0', ' ')


def _code_point(code: int) -> str:
    if 0 <= code <= 0x10FFFF:
        return chr(code)
    return ''


def parse_horary_dms(text: Any) -> float | None:
    match = re.search(r"(\d+)([NSEW])(\d+)(?:[′'](\d+))?", str(text))
    if not match:
        return None
    value = int(match.group(1)) + int(match.group(3)) / 60 + int(match.group(4) or 0) / 3600
    return -value if re.search(r'[SW]', match.group(2)) else value


def parse_horary_timezone(text: Any) -> float | None:
    value = str(text)
    match = re.search(r'GMT\s*([+-])(\d{1,2})(?::(\d{2}))?', value)
    if not match:
        match = re.search(r'\(\s*([+-])(\d{1,2}):(\d{2})\s*\)', value)
    if not match:
        return None
    hours = int(match.group(2)) + int(match.group(3) or 0) / 60
    value = -hours if match.group(1) == '-' else hours
    return int(value) if float(value).is_integer() else value


def format_horary_timezone(offset: float) -> str:
    total = round(abs(offset) * 60)
    hours, minutes = divmod(total, 60)
    return f"UTC{'-' if offset < 0 else '+'}{hours:02d}:{minutes:02d}"


def horary_house_of(longitude: float, houses: list[dict[str, Any]]) -> int | None:
    for index, house in enumerate(houses):
        start = house['longitude']
        end = houses[(index + 1) % len(houses)]['longitude']
        if (start <= longitude < end) if start < end else (longitude >= start or longitude < end):
            return house['house']
    return None


def parse_sotis_horary(html_text: Any, source_link: str = '') -> dict[str, Any]:
    if not isinstance(html_text, str) or not html_text.strip():
        raise AgentError('Sotis вернул пустой ответ.')
    nil_match = re.search(r'data-nil="([-\d.]+)"', html_text)
    if not nil_match:
        raise AgentError('В ответе Sotis нет данных карты. Проверьте ссылку.')
    ascendant = normalize_degrees(float(nil_match.group(1)) + 180)

    info_match = re.search(r'<div class="chart-info-one">([\s\S]*?)</div>\s*<svg', html_text)
    info_block = info_match.group(1) if info_match else ''
    info = [match.group(1).strip() for match in re.finditer(r'<div>([^<]*)</div>', info_block)]
    natal_match = re.search(r'data-t="(Натал:[^"]*)"', html_text)
    natal_raw = decode_html_entities(natal_match.group(1) if natal_match else '')
    natal = re.search(r'(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})', natal_raw)
    if not natal:
        raise AgentError('В ответе Sotis не найдены дата и время карты.')
    timezone = parse_horary_timezone(natal_raw)
    if timezone is None and len(info) > 1:
        timezone = parse_horary_timezone(info[1])
    if timezone is None:
        timezone = 0
    place_match = re.search(r"title='([^']+)'", natal_raw)
    place = place_match.group(1) if place_match else None
    name_match = re.search(r'class="title">\s*([^<]*?)\s*<div', html_text)
    name_raw = name_match.group(1) if name_match else ''
    name = name_raw if name_raw and not re.match(r'^NoName$', name_raw, re.IGNORECASE) else None
    latitude = parse_horary_dms(info[3]) if len(info) > 3 else None
    if latitude is None:
        lat_match = re.search(r"(\d+[NS]\d+(?:[′']\d+)?)\s*,?\s*$", natal_raw)
        latitude = parse_horary_dms(lat_match.group(1)) if lat_match else None
    longitude = parse_horary_dms(info[2]) if len(info) > 2 else None
    if longitude is None:
        lon_match = re.search(r"(\d+[EW]\d+(?:[′']\d+)?)", natal_raw)
        longitude = parse_horary_dms(lon_match.group(1)) if lon_match else None

    planets = []
    planet_pattern = re.compile(
        r'<circle\b[^>]*\bcx="([-\d.]+)"[^>]*\bcy="([-\d.]+)"[^>]*></circle>\s*'
        r'<g class="obj" data-t="#PLANET-0-(\d+)"[^>]*>([\s\S]*?)</g>')
    for match in planet_pattern.finditer(html_text):
        planet_name = HORARY_PLANETS.get(int(match.group(3)))
        if not planet_name:
            continue
        theta = math.atan2(400 - float(match.group(2)), float(match.group(1)) - 400) * 180 / math.pi
        longitude_value = normalize_degrees(theta + ascendant - 180)
        planets.append({
            'name': planet_name,
            'longitude': round_number(longitude_value),
            'sign': HORARY_SIGNS[int(longitude_value // 30)],
            'degree': round_number(longitude_value % 30),
            'retrograde': bool(re.search(r'>R</text>', match.group(4))),
        })
    if not planets:
        raise AgentError('В ответе Sotis не найдены положения планет.')

    cusps_raw = []
    cusp_pattern = re.compile(
        r"<g class=\"obj\" onClick=\"objClick\('HOUSE','0:(\d+)'\)\">"
        r'<text[^>]*>(\d+)</text><text[^>]*data-t="#CUSPID-0-\d+"[^>]*>([A-Z])</text></g>')
    for match in cusp_pattern.finditer(html_text):
        cusps_raw.append({'index': int(match.group(1)), 'degree': int(match.group(2)), 'letter': match.group(3)})
    if len(cusps_raw) != 12:
        raise AgentError('В ответе Sotis не найдены дома карты.')
    glyph_offset = ((int(ascendant // 30) - (ord(cusps_raw[0]['letter']) - 65)) % 12 + 12) % 12
    houses = []
    for cusp in cusps_raw:
        sign_index = (ord(cusp['letter']) - 65 + glyph_offset) % 12
        if cusp['index'] == 0:
            exact = ascendant
        elif cusp['index'] == 6:
            exact = (ascendant + 180) % 360
        else:
            exact = None
        longitude_value = exact if exact is not None else sign_index * 30 + cusp['degree'] - 0.5
        normalized = normalize_degrees(longitude_value)
        houses.append({
            'house': cusp['index'] + 1,
            'longitude': round_number(normalized),
            'sign': HORARY_SIGNS[int(normalized // 30)],
            'degree': round_number(exact % 30) if exact is not None else cusp['degree'],
        })

    for planet in planets:
        planet['house'] = horary_house_of(planet['longitude'], houses)

    speed_chart = {
        'date': f'{natal.group(3)}-{natal.group(2)}-{natal.group(1)}',
        'time': f'{natal.group(4)}:{natal.group(5)}:{natal.group(6)}',
        'timezone': timezone,
    }
    speeds = compute_planet_speeds(speed_chart)
    for planet in planets:
        motion = speeds.get(planet['name'])
        if not motion:
            continue
        planet['speed'] = motion['speed']
        planet['motion'] = motion['motion']
        planet['degreesToSignEnd'] = round_number(30 - planet['degree'])
        if motion['motion'] == 'stationary':
            planet['daysToIngress'] = None
        else:
            distance = (30 - planet['degree']) if motion['speed'] > 0 else planet['degree']
            planet['daysToIngress'] = round_number(distance / abs(motion['speed']), 2)

    aspects = []
    seen = set()
    aspect_pattern = re.compile(
        r'data-t="((?:Соединение|Оппозиция|Квадрат|Тригон|Секстиль|Квиконс) \(\d+\) [^"]+)"')
    aspect_parse = re.compile(
        r'^(\S+)\s+\((\d+)\)\s+(.+?)\s+(<>|><)\s+(.+?)\s+\((-?\d+)°(\d+)′(?:(\d+)″)?\)$')
    for match in aspect_pattern.finditer(html_text):
        text = decode_html_entities(match.group(1))
        if text in seen:
            continue
        seen.add(text)
        parsed = aspect_parse.match(text)
        if not parsed:
            continue
        orb = abs(int(parsed.group(6))) + int(parsed.group(7)) / 60 + int(parsed.group(8) or 0) / 3600
        aspects.append({
            'type': parsed.group(1),
            'angle': int(parsed.group(2)),
            'planetA': parsed.group(3).strip(),
            'planetB': parsed.group(5).strip(),
            'direction': parsed.group(4),
            'orb': round_number(orb),
            'orbText': f"{parsed.group(6)}°{parsed.group(7)}′{parsed.group(8) + '″' if parsed.group(8) else ''}",
        })

    chart = {
        'source': 'sotis-online',
        'sourceLink': source_link,
        'name': name,
        'date': speed_chart['date'],
        'time': speed_chart['time'],
        'timezone': timezone,
        'place': place,
        'latitude': round_number(latitude, 5) if latitude is not None else None,
        'longitude': round_number(longitude, 5) if longitude is not None else None,
        'ascendant': round_number(ascendant),
        'housesSystem': 'Плацидус',
        'houses': houses,
        'planets': planets,
        'aspects': aspects,
        'regiomontanus': compute_regiomontanus_houses({
            'date': speed_chart['date'],
            'time': speed_chart['time'],
            'timezone': timezone,
            'latitude': latitude,
            'longitude': longitude,
        }),
    }
    chart['moonVoidOfCourse'] = assess_moon_void_of_course(chart)
    return chart


# ---------------------------------------------------------------------------
# Sotis links / fetch / cache
# ---------------------------------------------------------------------------

SOTIS_HOSTS = {'sotis-online.ru', 'sotis-online.com', 'www.sotis-online.ru', 'www.sotis-online.com'}


def sotis_url(link: Any) -> str:
    if not isinstance(link, str) or not link.strip():
        raise AgentError('Некорректная ссылка Sotis.')
    raw = link.strip()
    candidate = raw if re.match(r'^[a-z][a-z0-9+.-]*:', raw, re.IGNORECASE) else f'https://{raw}'
    try:
        url = urlsplit(candidate)
    except ValueError as exc:
        raise AgentError('Некорректная ссылка Sotis.') from exc
    if url.scheme not in ('http', 'https') or url.hostname not in SOTIS_HOSTS:
        raise AgentError('Нужна ссылка на карту с сайта sotis-online.ru или sotis-online.com.')
    path = url.path or '/'
    port = f':{url.port}' if url.port else ''
    return f'https://{url.hostname}{port}{path}' + (f'?{url.query}' if url.query else '')


def horary_date_from_link(link: Any) -> dict[str, str] | None:
    normalized = sotis_url(link)
    query = parse_qs(urlsplit(normalized).query, keep_blank_values=True)
    chr_value = (query.get('chr') or [''])[0]
    params = {}
    for part in chr_value.split(';'):
        colon = part.find(':')
        if colon != -1:
            params[part[:colon].strip()] = part[colon + 1:].strip()
    dt = params.get('dt', '')
    if re.fullmatch(r'\d{14}', dt):
        return {
            'date': f'{dt[0:4]}-{dt[4:6]}-{dt[6:8]}',
            'time': f'{dt[8:10]}:{dt[10:12]}:{dt[12:14]}',
        }
    return None


def format_gmt_parameter(offset: float) -> str:
    total = round(abs(offset) * 60)
    hours, minutes = divmod(total, 60)
    return f"{'-' if offset < 0 else '+'}{hours:02d}:{minutes:02d}"


def horary_link_from_request(request: Any) -> str:
    if not isinstance(request, dict):
        raise AgentError('Укажите данные хорара.')
    if not is_iso_date(request.get('date')):
        raise AgentError('Укажите корректную дату хорара в формате YYYY-MM-DD.')
    if not is_horary_time(request.get('time')):
        raise AgentError('Укажите корректное время хорара в формате HH:mm.')
    if not _finite_number(request.get('latitude')) or not -90 <= request['latitude'] <= 90:
        raise AgentError('Укажите широту места хорара.')
    if not _finite_number(request.get('longitude')) or not -180 <= request['longitude'] <= 180:
        raise AgentError('Укажите долготу места хорара.')
    if not _finite_number(request.get('timezone')) or not -14 <= request['timezone'] <= 14:
        raise AgentError('Укажите смещение UTC для хорара.')
    dt = request['date'].replace('-', '') + request['time'].replace(':', '').ljust(6, '0')[:6]
    chr_value = (f"dt:{dt};sx:w;lat:{_js_number(request['latitude'])};"
                 f"lon:{_js_number(request['longitude'])};gmt:{format_gmt_parameter(request['timezone'])}")
    return 'https://sotis-online.ru/?' + urlencode({'chr': chr_value, 'opt': 'scr:Horary2'})


def fetch_sotis_horary(link: Any, fetch_impl: FetchImpl = default_fetch) -> dict[str, Any]:
    normalized = sotis_url(link)
    response = _fetch(
        fetch_impl,
        normalized,
        headers={
            'user-agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                           'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'),
            'accept': 'text/html,application/xhtml+xml',
        },
        timeout=30.0,
    )
    if not response.ok:
        raise AgentError(f'Sotis вернул HTTP {response.status_code}.')
    return parse_sotis_horary(response.text, normalized)


def check_horary_cache(files: dict[str, str], fingerprint: str) -> str:
    has_snapshot = _exists(files['snapshot'])
    has_note = _exists(files['note'])
    if not has_snapshot and not has_note:
        return 'missing'
    if not has_note:
        return 'unknown'
    note = _read_text(files['note'])
    saved = _saved_fingerprint(note or '')
    if not saved:
        return 'unknown'
    return 'match' if saved == fingerprint else 'conflict'


def format_horary_degree(value: Any) -> str:
    text = f'{float(value):.2f}'
    if text.endswith('.00'):
        return text[:-3] + '°'
    if re.search(r'\.\d0$', text):
        return text[:-1] + '°'
    return text + '°'


def _planet_order(name: str) -> int:
    base = re.sub(r'\s*\(.*\)$', '', name)
    try:
        return HORARY_PLANET_ORDER.index(base)
    except ValueError:
        return 99


def render_horary_note(*, client: str, chart: dict[str, Any], fingerprint: str,
                       question: str = '') -> str:
    place = escape_text(chart['place']) if chart.get('place') else 'не указано'
    if chart.get('latitude') is not None and chart.get('longitude') is not None:
        coordinates = f"{escape_text(chart['latitude'])}, {escape_text(chart['longitude'])}"
    else:
        coordinates = 'не указаны'
    planets = sorted(chart['planets'], key=lambda planet: _planet_order(planet['name']))
    planet_rows = '\n'.join(
        f"| {escape_text(planet['name'])} | {escape_text(planet['sign'])} | "
        f"{format_horary_degree(planet['degree'])} | "
        f"{planet['house'] if planet.get('house') is not None else '—'} | "
        f"{'R' if planet.get('retrograde') else '—'} |"
        for planet in planets)
    house_rows = '\n'.join(
        f"| {house['house']} | {escape_text(house['sign'])} | {format_horary_degree(house['degree'])} |"
        for house in chart['houses'])
    aspects = sorted(chart['aspects'], key=lambda aspect: (
        aspect['orb'], HORARY_ASPECT_ORDER.index(aspect['type'])
        if aspect['type'] in HORARY_ASPECT_ORDER else -1))
    aspect_rows = '\n'.join(
        f"| {escape_text(aspect['type'])} | {escape_text(aspect['planetA'])} | "
        f"{escape_text(aspect['planetB'])} | {escape_text(aspect['orbText'])} | "
        f"{'сходящийся' if aspect['direction'] == '><' else 'расходящийся'} |"
        for aspect in aspects)
    speed_rows = '\n'.join(
        f"| {escape_text(planet['name'])} | {'+' if planet['speed'] > 0 else ''}{planet['speed']} | "
        f"{'ретро' if planet.get('motion') == 'retrograde' else ('стационар' if planet.get('motion') == 'stationary' else 'директ')} | "
        f"{planet.get('daysToIngress') if planet.get('daysToIngress') is not None else '—'} |"
        for planet in planets if _finite_number(planet.get('speed')))
    regio = chart.get('regiomontanus')
    regio_rows = '\n'.join(
        f"| {house['house']} | {escape_text(house['sign'])} | {format_horary_degree(house['degree'])} |"
        for house in (regio.get('houses') or [])) if regio else ''
    void = chart.get('moonVoidOfCourse')
    if void:
        if void.get('effective'):
            void_of_course = 'Да, Луна без курса: сходящихся мажорных аспектов до выхода из знака нет.'
        elif void.get('voidOfCourse'):
            void_of_course = ('Формально да, но знак Луны входит в классические исключения '
                              '(Телец, Рак, Стрелец, Рыбы).')
        else:
            void_of_course = 'Нет: есть сходящийся мажорный аспект до выхода Луны из знака.'
    else:
        void_of_course = 'Недостаточно данных.'
    link = chart.get('sourceLink') or ''
    if not re.match(r'^https://(?:www\.)?sotis-online\.(?:ru|com)/', link):
        link = ''
    ascendant_house = chart['houses'][0] if chart.get('houses') else None
    if ascendant_house:
        ascendant_text = f"{format_horary_degree(ascendant_house['degree'])} {escape_text(ascendant_house['sign'])}"
    else:
        ascendant_text = (f"{format_horary_degree(chart['ascendant'] % 30)} "
                          f"{escape_text(HORARY_SIGNS[int(chart['ascendant'] // 30)])}")
    question_block = f"## Вопрос\n\n{escape_text(question)}\n\n" if question else ''
    regio_block = (f"\n## Дома Региомонтана\n\n| Дом | Знак | Градус |\n| --- | --- | --- |\n{regio_rows}\n"
                   if regio_rows else '')
    speed_block = (f"\n## Скорости планет\n\n| Планета | Скорость, °/сут | Движение | Дней до ингрессии |\n"
                   f"| --- | --- | --- | --- |\n{speed_rows}\n" if speed_rows else '')
    return (
        f"---\ntype: horary\ndate: {_js_string(chart['date'])}\n"
        f"time: {_js_string(chart['time'])}\nclient: {_js_string(client)}\n"
        f"question: {_js_string(question or '')}\n"
        f"request_fingerprint: {_js_string(fingerprint)}\n"
        f'source: "Sotis Online"\nsource_link: {_js_string(link)}\n---\n\n'
        f"# Хорар на {escape_text(chart['date'])} {escape_text(chart['time'][:5])}\n\n"
        f"{question_block}## Исходные данные\n\n"
        f"- **Момент:** {escape_text(chart['date'])} {escape_text(chart['time'])} ({format_horary_timezone(chart['timezone'])})\n"
        f"- **Место:** {place}\n"
        f"- **Координаты:** {coordinates}\n"
        f"- **Система домов:** {escape_text(chart['housesSystem'])}\n"
        f"- **Асцендент:** {ascendant_text}\n\n"
        f"## Дома\n\n| Дом | Знак | Градус |\n| --- | --- | --- |\n{house_rows}\n"
        f"{regio_block}\n## Планеты\n\n| Планета | Знак | Градус | Дом | Ретро |\n"
        f"| --- | --- | --- | --- | --- |\n{planet_rows}\n"
        f"{speed_block}\n## Аспекты\n\n| Аспект | Точка A | Точка B | Орбис | Тип |\n"
        f"| --- | --- | --- | --- | --- |\n{aspect_rows or '| — | — | — | — |'}\n\n"
        f"## Луна без курса\n\n{void_of_course}\n\n"
        f"## Источник\n\n"
        f"{f'- [Карта Sotis Online]({link})' if link else '- Ссылка на источник не сохранена.'}\n"
    )


def run_horary(input_data: dict[str, Any], *, vault: str,
               fetch_impl: FetchImpl = default_fetch) -> dict[str, Any]:
    if not isinstance(input_data, dict):
        raise AgentError('Укажите данные хорара.')
    client_spec = input_data.get('client') or {}
    client = resolve_client(vault, client_spec.get('firstName'), client_spec.get('lastName'), client_spec.get('slug'))
    if client['isNew'] and client['similar'] and input_data.get('confirmNewClient') is not True:
        return _confirmation(client, 'new_client')
    if input_data.get('link'):
        from_link = horary_date_from_link(input_data['link'])
        link = sotis_url(input_data['link'])
        if not from_link:
            raise AgentError('В ссылке Sotis нет даты и времени карты. Передайте данные хорара вручную.')
        date, time = from_link['date'], from_link['time']
    else:
        link = horary_link_from_request(input_data.get('request'))
        date, time = input_data['request']['date'], input_data['request']['time']
    if isinstance(input_data.get('question'), str):
        question = input_data['question'].strip()
    else:
        request_question = (input_data.get('request') or {}).get('question')
        question = request_question.strip() if isinstance(request_question, str) else ''
    files = horary_paths(vault, client['slug'], date, time)
    fingerprint = request_fingerprint({'source': 'sotis-online', 'link': link, 'question': question})
    cache = check_horary_cache(files, fingerprint)
    if cache == 'missing' and input_data.get('cacheAction') == 'use_existing':
        raise AgentError('Сохранённых файлов хорара нет — выполните обычный расчёт.')
    if cache == 'match' and input_data.get('cacheAction') != 'replace':
        return {'status': 'existing', 'reason': 'match', 'files': files}

    resume = False
    if cache == 'unknown' and input_data.get('cacheAction') == 'resume':
        if _exists(files['note']):
            return {'status': 'confirmation_required', 'reason': 'note_exists', 'files': files}
        resume = True
    conflict = ((input_data.get('cacheAction') == 'replace' and cache != 'missing')
                or (cache != 'missing' and cache != 'match' and not resume))
    if conflict and input_data.get('cacheAction') == 'use_existing':
        return {'status': 'existing', 'reason': cache, 'files': files}
    if conflict and input_data.get('cacheAction') != 'replace':
        return {'status': 'confirmation_required', 'reason': cache, 'files': files}

    os.makedirs(os.path.dirname(files['snapshot']), mode=0o700, exist_ok=True)
    os.makedirs(os.path.dirname(files['note']), mode=0o700, exist_ok=True)
    stage = tempfile.mkdtemp(prefix='.staging-', dir=files['client']) if conflict else None
    keys = ('snapshot', 'note')
    working = ({key: os.path.join(stage, os.path.basename(files[key])) for key in keys}
               if stage else files)
    try:
        if resume:
            saved = json.loads(_read_text(files['snapshot']) or 'null')
            chart = saved.get('chart', saved) if isinstance(saved, dict) else saved
            chart_source = 'cache'
        else:
            chart = fetch_sotis_horary(link, fetch_impl)
            chart_source = 'api'
            request = input_data.get('request') or {}
            if request.get('place') and not chart.get('place'):
                chart['place'] = request['place']
            if _finite_number(request.get('latitude')):
                chart['latitude'] = request['latitude']
            if _finite_number(request.get('longitude')):
                chart['longitude'] = request['longitude']
            if chart['date'] != date or chart['time'][:5] != time[:5]:
                raise AgentError('Sotis вернул карту на другое время. Проверьте ссылку или данные.')
            fetched_at = datetime.now(dt_timezone.utc)
            raw = json.dumps(
                {'chart': chart,
                 'fetchedAt': fetched_at.strftime('%Y-%m-%dT%H:%M:%S.') + f'{fetched_at.microsecond // 1000:03d}Z'},
                ensure_ascii=False, indent=2) + '\n'
            try:
                _write_text(working['snapshot'], raw, exclusive=not stage)
            except FileExistsError:
                _write_text(working['snapshot'], raw)
        note = render_horary_note(client=client['name'], chart=chart, fingerprint=fingerprint, question=question)
        note_source = 'created'
        try:
            _write_text(working['note'], note, exclusive=not stage)
        except FileExistsError:
            note_source = 'existing'
        backup = None
        if stage:
            history = os.path.join(files['client'], '.history')
            os.makedirs(history, mode=0o700, exist_ok=True)
            backup = tempfile.mkdtemp(prefix=f"{date}-{time[:5].replace(':', '')}-", dir=history)
            for key in keys:
                try:
                    shutil.copyfile(files[key], os.path.join(backup, os.path.basename(files[key])))
                except FileNotFoundError:
                    pass
            for key in keys:
                os.replace(working[key], files[key])
            note_source = 'replaced'
        result = {
            'status': 'ok',
            'files': files,
            'sources': {'chart': chart_source, 'note': note_source},
        }
        if backup:
            result['backup'] = backup
        return result
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def render_horary_decoding_note(*, client: str, date: str, time: str, question: str = '',
                                fingerprint: str, body: str) -> str:
    if not is_iso_date(date):
        raise AgentError('Некорректная дата хорара.')
    if not is_horary_time(time):
        raise AgentError('Некорректное время хорара.')
    if not isinstance(fingerprint, str) or not FINGERPRINT_RE.match(fingerprint):
        raise AgentError('Некорректный отпечаток хорарной карты.')
    text = body.strip() if isinstance(body, str) else ''
    if not text:
        raise AgentError('Пустой текст расшифровки.')
    stamp = f"{date}-{time[:5].replace(':', '')}"
    note_time = f'{time}:00' if len(time) == 5 else time
    title = '' if text.startswith('# ') else f'# Расшифровка хорара на {date} {time[:5]}\n\n'
    return (
        f"---\ntype: horary-decoding\ndate: {_js_string(date)}\n"
        f"time: {_js_string(note_time)}\nclient: {_js_string(client)}\n"
        f"question: {_js_string(question or '')}\n"
        f'source: "[[{stamp}-Хорар]]"\n'
        f"request_fingerprint: {_js_string(fingerprint)}\n---\n\n{title}{text}\n"
    )


def run_horary_decoding(input_data: dict[str, Any], *, vault: str) -> dict[str, Any]:
    if not isinstance(input_data, dict):
        raise AgentError('Укажите данные расшифровки.')
    client_spec = input_data.get('client') or {}
    client = resolve_client(vault, client_spec.get('firstName'), client_spec.get('lastName'), client_spec.get('slug'))
    if client['isNew'] and client['similar'] and input_data.get('confirmNewClient') is not True:
        return _confirmation(client, 'new_client')
    files = horary_decoding_paths(vault, client['slug'], input_data.get('date'), input_data.get('time'))
    source = _read_text(files['source'])
    if source is None:
        raise AgentError('Сначала постройте хорарную карту: базовая заметка не найдена.')
    source_frontmatter = _frontmatter(source)
    fingerprint = frontmatter_value(source_frontmatter, 'request_fingerprint')
    if not FINGERPRINT_RE.match(fingerprint):
        raise AgentError('В базовой заметке нет корректного request_fingerprint.')
    if input_data.get('request_fingerprint') and input_data['request_fingerprint'] != fingerprint:
        raise AgentError('Отпечаток расшифровки не совпадает с базовой картой.')
    if isinstance(input_data.get('question'), str):
        question = input_data['question'].strip()
    else:
        question = frontmatter_value(source_frontmatter, 'question')
    note = render_horary_decoding_note(
        client=client.get('name') or client['slug'],
        date=input_data['date'], time=input_data['time'], question=question,
        fingerprint=fingerprint, body=input_data.get('body'))

    previous = _read_text(files['note'])
    if previous is not None:
        saved = frontmatter_value(_frontmatter(previous), 'request_fingerprint')
        if saved == fingerprint and input_data.get('cacheAction') != 'replace':
            return {'status': 'existing', 'reason': 'match', 'files': files}
        if input_data.get('cacheAction') != 'replace':
            return {'status': 'confirmation_required',
                    'reason': 'conflict' if saved else 'unknown', 'files': files}

    os.makedirs(os.path.dirname(files['note']), mode=0o700, exist_ok=True)
    backup = None
    if previous is not None:
        history = os.path.join(files['client'], '.history')
        os.makedirs(history, mode=0o700, exist_ok=True)
        backup = tempfile.mkdtemp(
            prefix=f"{input_data['date']}-{input_data['time'][:5].replace(':', '')}-decoding-",
            dir=history)
        _write_text(os.path.join(backup, os.path.basename(files['note'])), previous)
    _write_text(files['note'], note)
    result = {
        'status': 'ok',
        'files': files,
        'sources': {'note': 'created' if previous is None else 'replaced'},
    }
    if backup:
        result['backup'] = backup
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    try:
        raw = sys.stdin.read(1_000_001)
        if len(raw) > 1_000_000:
            raise AgentError('Входной JSON слишком большой.')
        try:
            input_data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise AgentError('Передайте корректный JSON через стандартный ввод.') from exc
        if not isinstance(input_data, dict):
            raise AgentError('Передайте корректный JSON через стандартный ввод.')
        vault = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'astro-docs')
        action = input_data.get('action')
        if action == 'search_locality':
            result = {'status': 'ok', 'places': search_localities(input_data.get('name'))}
        elif action == 'utc_offsets':
            result = {'status': 'ok', 'offsets': utc_offsets(
                input_data.get('timeZone'), input_data.get('date'), input_data.get('time'))}
        elif action == 'list_clients':
            result = {'status': 'ok', 'clients': list_clients(vault)}
        elif action == 'transit':
            result = run_transit(input_data, vault=vault)
        elif action == 'horary':
            result = run_horary(input_data, vault=vault)
        elif action == 'horary_decoding':
            result = run_horary_decoding(input_data, vault=vault)
        else:
            raise AgentError('Неизвестное действие агента.')
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + '\n')
        return 0
    except AgentError as exc:
        sys.stdout.write(json.dumps({'status': 'error', 'message': str(exc)}, ensure_ascii=False) + '\n')
        return 1
    except Exception:  # noqa: BLE001 - never leak personal data or tracebacks
        sys.stdout.write(json.dumps({'status': 'error', 'message': 'Внутренняя ошибка агента.'},
                                    ensure_ascii=False) + '\n')
        return 1


if __name__ == '__main__':
    sys.exit(main())
