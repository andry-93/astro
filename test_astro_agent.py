import json
import math
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import lzstring
import pytest

import astro_agent as agent

ROOT = Path(__file__).resolve().parent


def response(text: str, status: int = 200) -> agent.HttpResponse:
    return agent.HttpResponse(status, text)


def test_transliterates_first_and_last_name_into_safe_folder():
    assert agent.client_slug('Иван', 'Иванов') == 'ivan-ivanov'


def test_places_raw_responses_and_note_in_client_folders():
    base = os.path.join('/vault', 'Clients', 'ivan-ivanov')
    assert agent.transit_paths('/vault', 'ivan-ivanov', '2026-11-30') == {
        'client': base,
        'snapshot': os.path.join(base, 'raw', 'transits-2026-11-30.json'),
        'intervals': os.path.join(base, 'raw', 'transits-2026-11-30-intervals.json'),
        'interpretations': os.path.join(base, 'raw', 'transits-2026-11-30-interpretations.json'),
        'note': os.path.join(base, 'Transits', '2026-11-30-Транзиты.md'),
    }


def test_refuses_folder_escape_through_client_name_or_date():
    with pytest.raises(ValueError):
        agent.transit_paths('/vault', '../other', '2026-11-30')
    with pytest.raises(ValueError):
        agent.transit_paths('/vault', 'ivan-ivanov', '../other')
    with pytest.raises(ValueError):
        agent.transit_paths('/vault', 'ivan-ivanov', '2026-02-30')


def test_saves_raw_json_and_reuses_it_without_a_request(tmp_path):
    file = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')['snapshot']
    raw = '{\n  "result": [1, 2]\n}\n'
    calls = []

    def fetch_raw():
        calls.append(1)
        return raw

    first = agent.get_or_fetch_raw(file, fetch_raw)
    second = agent.get_or_fetch_raw(file, fetch_raw)
    assert first['source'] == 'api'
    assert second['source'] == 'cache'
    assert len(calls) == 1
    assert Path(file).read_text(encoding='utf-8') == raw
    assert second['value'] == {'result': [1, 2]}


def test_fingerprint_ignores_key_order_and_detects_transit_time_change():
    one = {'natal': {'date': '2000-01-01'}, 'transit': {'date': '2026-11-30', 'time': '12:00'}}
    same = {'transit': {'time': '12:00', 'date': '2026-11-30'}, 'natal': {'date': '2000-01-01'}}
    other = {**one, 'transit': {**one['transit'], 'time': '13:00'}}
    assert len(agent.request_fingerprint(one)) == 64
    assert agent.request_fingerprint(one) == agent.request_fingerprint(same)
    assert agent.request_fingerprint(one) != agent.request_fingerprint(other)


def test_cache_is_not_considered_matching_for_unknown_or_changed_parameters(tmp_path):
    files = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')
    fingerprint = 'a' * 64
    assert agent.check_cache(files, fingerprint) == 'missing'
    os.makedirs(os.path.dirname(files['snapshot']), exist_ok=True)
    Path(files['snapshot']).write_text('{}', encoding='utf-8')
    assert agent.check_cache(files, fingerprint) == 'unknown'
    os.makedirs(os.path.dirname(files['note']), exist_ok=True)
    Path(files['note']).write_text(f'---\nrequest_fingerprint: "{fingerprint}"\n---\n', encoding='utf-8')
    assert agent.check_cache(files, fingerprint) == 'match'
    assert agent.check_cache(files, 'b' * 64) == 'conflict'


def test_creates_readable_note_with_yaml_planets_aspects_and_safe_interpretations():
    source = {'datetime': '2000-01-01T09:00:27Z', 'timezone': 3, 'latitude': 10,
              'longitude': 20, 'hsys': 'Placidus', 'place': 'Город'}
    note = agent.render_transit_note(
        client='Иван Иванов',
        date='2026-11-30',
        fingerprint='a' * 64,
        snapshot={'success': True, 'data': {
            'natal': {'sourceData': source},
            'transit': {'sourceData': source, 'result': {'snapshot': {
                'transitingPlanets': [
                    {'name': 'Sun', 'longitude': 5, 'isRetrograde': False},
                    {'name': 'Mars', 'longitude': 35, 'isRetrograde': False},
                ],
                'crossPlanetAspects': [
                    {'planetA': 'Sun', 'planetB': 'Moon', 'aspectType': 'Trine', 'orb': 0.5}],
                'crossPlanetToCuspAspects': [],
            }}},
        }},
        intervals={'success': True, 'data': {'cycles': []}},
        interpretations={'success': True, 'data': {'items': [
            {'category': 'planet-in-sign', 'planet': 'Sun', 'sign': 'Aries',
             'text': '<script>alert(1)</script>'},
        ]}},
    )
    assert note.startswith('---\ntype: transits\n')
    assert 'request_fingerprint: "' + 'a' * 64 + '"' in note
    assert '2000-01-01 12:00:27' in note
    assert '## Положения планет' in note
    assert 'Солнце' in note
    assert 'Телец, 5.00°' in note
    assert '## Аспекты' in note
    assert '&lt;script&gt;' in note
    assert '<script>' not in note


def test_restores_original_request_from_compressed_astrodoc_link():
    request = {'natal': {'date': '2000-01-01'}, 'transit': {'date': '2026-11-30'}}
    encoded = lzstring.LZString().compressToEncodedURIComponent(
        json.dumps({'request': request, 'metadata': {'version': 1}}, ensure_ascii=False))
    assert agent.request_from_link(f'https://astrodoc.pro/transity-raschet/decoding?r={encoded}') == request
    with pytest.raises(ValueError):
        agent.request_from_link(f'https://example.com/transity-raschet/decoding?r={encoded}')
    with pytest.raises(ValueError):
        agent.request_from_link('https://astrodoc.pro/transity-raschet/decoding')


def test_builds_interval_request_with_timezone_aware_local_time():
    snapshot = {'data': {
        'natal': {'sourceData': {'datetime': '2000-01-01T23:30:00Z', 'timezone': 3,
                                 'latitude': 10, 'longitude': 20, 'hsys': 'Placidus',
                                 'place': 'Место', 'name': 'Имя'}},
        'transit': {'sourceData': {'datetime': '2026-11-30T23:30:00Z', 'timezone': 5.5,
                                   'latitude': 11, 'longitude': 21, 'hsys': 'Placidus',
                                   'place': 'Город', 'name': 'Событие'}},
    }}
    assert agent.interval_request(snapshot) == {
        'natal': {'date': '2000-01-02', 'time': '02:30', 'place': 'Место', 'name': 'Имя',
                  'timezone': 3, 'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'},
        'transit': {'date': '2026-12-01', 'time': '05:00', 'place': 'Город',
                    'timezone': 5.5, 'latitude': 11, 'longitude': 21, 'hsys': 'Placidus'},
    }


def test_keeps_local_time_seconds_in_interval_request():
    source = {'datetime': '2000-01-01T23:30:27Z', 'timezone': 3, 'latitude': 10,
              'longitude': 20, 'hsys': 'Placidus', 'place': 'Город'}
    snapshot = {'data': {'natal': {'sourceData': source}, 'transit': {'sourceData': source}}}
    request = agent.interval_request(snapshot)
    assert request['natal']['time'] == '02:30:27'
    assert request['transit']['time'] == '02:30:27'


def test_selects_interpretations_across_the_360_degree_boundary():
    snapshot = {'data': {
        'natal': {'result': {'houses': {'houses': [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320]}}},
        'transit': {'result': {'snapshot': {
            'transitingPlanets': [{'name': 'Sun', 'longitude': 5}],
            'crossPlanetAspects': [{'planetA': 'Sun', 'planetB': 'Moon', 'aspectType': 'Trine'}],
            'crossPlanetToCuspAspects': [{'planet': 'Sun', 'cusp': 1, 'aspectType': 'Conjunction'}],
        }}},
    }}
    assert agent.dictionary_request(snapshot) == {'chart': 'transit', 'items': [
        {'category': 'planet-in-sign', 'planet': 'Sun', 'sign': 'Aries'},
        {'category': 'planet-in-house', 'planet': 'Sun', 'house': 1},
        {'category': 'planet-aspect', 'planetA': 'Sun', 'aspect': 'Trine', 'planetB': 'Moon'},
        {'category': 'house-aspect', 'planet': 'Sun', 'aspect': 'Conjunction', 'house': 1},
    ]}


def test_fetches_three_responses_creates_note_and_does_not_call_api_again(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'place': 'Город', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    input_data = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
                  'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}}}
    source = {'datetime': '2000-01-01T09:00:00Z', 'timezone': 3, 'latitude': 10,
              'longitude': 20, 'hsys': 'Placidus', 'place': 'Город'}
    snapshot = {'success': True, 'data': {
        'natal': {'sourceData': source, 'result': {'houses': {
            'houses': [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320]}}},
        'transit': {'sourceData': source, 'result': {'snapshot': {
            'transitingPlanets': [{'name': 'Sun', 'longitude': 5}],
            'crossPlanetAspects': [], 'crossPlanetToCuspAspects': []}}},
    }}
    responses = {
        'snapshot': json.dumps(snapshot, ensure_ascii=False),
        'intervals': '{"success":true,"data":{"cycles":[]}}',
        'interpretations': '{"success":true,"data":{"items":[]}}',
    }
    calls = []

    def post(endpoint, body):
        calls.append(endpoint)
        return responses[endpoint]

    first = agent.run_transit(input_data, vault=str(tmp_path), post=post)
    second = agent.run_transit(input_data, vault=str(tmp_path), post=post)
    assert first['status'] == 'ok'
    assert second['status'] == 'ok'
    assert calls == ['snapshot', 'intervals', 'interpretations']
    assert Path(first['files']['snapshot']).read_text(encoding='utf-8') == responses['snapshot']
    assert '# Транзиты на 2026-11-30' in Path(first['files']['note']).read_text(encoding='utf-8')


def test_posts_json_only_to_known_apis_and_rejects_bad_response():
    raw = '{"success":true,"data":{"cycles":[]}}'

    def fetch_impl(url, **kwargs):
        assert url == 'https://astrodoc.pro/api/astro/transit/intervals'
        assert kwargs['method'] == 'POST'
        assert kwargs['headers']['content-type'] == 'application/json'
        assert kwargs['json_body'] == {'example': True}
        return response(raw, 201)

    assert agent.post_astro('intervals', {'example': True}, fetch_impl=fetch_impl) == raw
    with pytest.raises(ValueError):
        agent.post_astro('unknown', {}, fetch_impl=fetch_impl)
    with pytest.raises(ValueError):
        agent.post_astro('snapshot', {}, fetch_impl=lambda url, **kwargs: response('{"success":false}'))


def test_does_not_send_request_without_coordinates_or_with_invalid_time(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    base = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
            'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}}}
    post = lambda endpoint, body: pytest.fail('API не должен вызываться')
    with pytest.raises(ValueError, match='широт'):
        agent.run_transit(
            {**base, 'request': {**base['request'], 'natal': {**point, 'latitude': None}}},
            vault=str(tmp_path), post=post)
    with pytest.raises(ValueError, match='врем'):
        agent.run_transit(
            {**base, 'request': {**base['request'], 'transit': {**point, 'time': '25:00'}}},
            vault=str(tmp_path), post=post)


def test_asks_on_conflict_and_uses_existing_cache_without_api(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    input_data = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
                  'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}}}
    files = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')
    os.makedirs(os.path.dirname(files['snapshot']), exist_ok=True)
    os.makedirs(os.path.dirname(files['note']), exist_ok=True)
    Path(files['snapshot']).write_text('{"old":true}', encoding='utf-8')
    Path(files['note']).write_text(f'---\nrequest_fingerprint: "{"b" * 64}"\n---\nМоя заметка\n', encoding='utf-8')
    post = lambda endpoint, body: pytest.fail('API не должен вызываться')
    assert agent.run_transit(input_data, vault=str(tmp_path), post=post)['status'] == 'confirmation_required'
    assert agent.run_transit({**input_data, 'cacheAction': 'use_existing'},
                             vault=str(tmp_path), post=post)['status'] == 'existing'
    assert Path(files['snapshot']).read_text(encoding='utf-8') == '{"old":true}'
    assert 'Моя заметка' in Path(files['note']).read_text(encoding='utf-8')


def test_resumes_incomplete_cache_without_recomputing_after_confirmation(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'place': 'Город', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    input_data = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
                  'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}}}
    files = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')
    source = {'datetime': '2000-01-01T09:00:00Z', **point}
    snapshot = {'success': True, 'data': {
        'natal': {'sourceData': source, 'result': {'houses': {
            'houses': [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320]}}},
        'transit': {'sourceData': source, 'result': {'snapshot': {
            'transitingPlanets': [{'name': 'Sun', 'longitude': 5}],
            'crossPlanetAspects': [], 'crossPlanetToCuspAspects': []}}},
    }}
    os.makedirs(os.path.dirname(files['snapshot']), exist_ok=True)
    Path(files['snapshot']).write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
    calls = []

    def post(endpoint, body):
        calls.append(endpoint)
        return json.dumps({'success': True, 'data': {'cycles': []} if endpoint == 'intervals' else {'items': []}})

    assert agent.run_transit(input_data, vault=str(tmp_path), post=post)['status'] == 'confirmation_required'
    assert agent.run_transit({**input_data, 'cacheAction': 'resume'}, vault=str(tmp_path), post=post)['status'] == 'ok'
    assert calls == ['intervals', 'interpretations']


def test_does_not_start_when_note_exists_without_raw_cache(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    input_data = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
                  'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}}}
    files = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')
    os.makedirs(os.path.dirname(files['note']), exist_ok=True)
    Path(files['note']).write_text('Моя заметка', encoding='utf-8')
    result = agent.run_transit(input_data, vault=str(tmp_path),
                               post=lambda endpoint, body: pytest.fail('API не должен вызываться'))
    assert result['status'] == 'confirmation_required'
    assert result['reason'] == 'note_exists'
    assert Path(files['note']).read_text(encoding='utf-8') == 'Моя заметка'


def test_keeps_previous_files_and_replaces_conflicting_cache_after_confirmation(tmp_path):
    point = {'date': '2000-01-01', 'time': '12:00', 'place': 'Город', 'timezone': 3,
             'latitude': 10, 'longitude': 20, 'hsys': 'Placidus'}
    input_data = {'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
                  'request': {'natal': point, 'transit': {**point, 'date': '2026-11-30'}},
                  'cacheAction': 'replace'}
    files = agent.transit_paths(str(tmp_path), 'ivan-ivanov', '2026-11-30')
    os.makedirs(os.path.dirname(files['snapshot']), exist_ok=True)
    os.makedirs(os.path.dirname(files['note']), exist_ok=True)
    Path(files['snapshot']).write_text('{"old":true}', encoding='utf-8')
    Path(files['note']).write_text(f'---\nrequest_fingerprint: "{"b" * 64}"\n---\nМоя заметка\n', encoding='utf-8')
    source = {'datetime': '2000-01-01T09:00:00Z', **point}
    snapshot = {'success': True, 'data': {
        'natal': {'sourceData': source, 'result': {'houses': {
            'houses': [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320]}}},
        'transit': {'sourceData': source, 'result': {'snapshot': {
            'transitingPlanets': [{'name': 'Sun', 'longitude': 5}],
            'crossPlanetAspects': [], 'crossPlanetToCuspAspects': []}}},
    }}

    def post(endpoint, body):
        return json.dumps(snapshot if endpoint == 'snapshot'
                          else {'success': True, 'data': {'cycles': []} if endpoint == 'intervals' else {'items': []}})

    result = agent.run_transit(input_data, vault=str(tmp_path), post=post)
    assert result['status'] == 'ok'
    assert json.loads(Path(files['snapshot']).read_text(encoding='utf-8'))['success'] is True
    backups = os.listdir(os.path.join(files['client'], '.history'))
    backup = backups[0]
    assert Path(files['client'], '.history', backup, os.path.basename(files['snapshot'])).read_text(
        encoding='utf-8') == '{"old":true}'
    assert 'Моя заметка' in Path(files['client'], '.history', backup,
                                 os.path.basename(files['note'])).read_text(encoding='utf-8')


def test_searches_localities_and_returns_place_choices():
    def fetch_impl(url, **kwargs):
        parsed = urlsplit(url)
        assert parsed.scheme == 'https'
        assert parsed.hostname == 'astrodoc.pro'
        assert parsed.path == '/api/locality/search'
        assert parse_qs(parsed.query)['name'] == ['Москва']
        return response(json.dumps({'success': True, 'data': [{
            'geonameid': 1, 'asciiname_ru': 'Москва', 'latitude': '55.75',
            'longitude': '37.62', 'time_zone': 'Europe/Moscow',
            'country_data': {'name_ru': 'Россия'},
            'admin1_data': {'asciiname_ru': 'Москва'},
        }]}, ensure_ascii=False))

    assert agent.search_localities('Москва', fetch_impl=fetch_impl) == [{
        'id': 1, 'name': 'Москва', 'country': 'Россия', 'region': 'Москва',
        'latitude': 55.75, 'longitude': 37.62, 'timeZone': 'Europe/Moscow',
    }]
    with pytest.raises(ValueError, match='символ'):
        agent.search_localities('a', fetch_impl=fetch_impl)


def test_detects_historical_utc_offset_and_clock_changes():
    assert agent.utc_offsets('Europe/Moscow', '2000-01-15', '12:00') == [3]
    assert agent.utc_offsets('Europe/Moscow', '2000-07-15', '12:00') == [4]
    assert agent.utc_offsets('America/New_York', '2024-11-03', '01:30') == [-5, -4]
    assert agent.utc_offsets('America/New_York', '2024-03-10', '02:30') == []
    with pytest.raises(ValueError, match='пояс'):
        agent.utc_offsets(None, '2000-01-15', '12:00')


def test_cli_provides_utc_offset_without_a_transit_request():
    input_data = json.dumps({'action': 'utc_offsets', 'timeZone': 'Europe/Moscow',
                             'date': '2000-01-15', 'time': '12:00'})
    result = subprocess.run([sys.executable, 'astro_agent.py'], input=input_data,
                            capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {'status': 'ok', 'offsets': [3]}


def test_cli_reports_json_error_without_leaking_input():
    result = subprocess.run([sys.executable, 'astro_agent.py'], input='личная-строка',
                            capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 1
    assert json.loads(result.stdout)['status'] == 'error'
    assert 'личная-строка' not in result.stdout


def sotis_horary_fixture() -> str:
    ascendant = 140
    house_letters = ['G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R']
    house_degrees = [20, 9, 3, 5, 16, 23, 20, 9, 3, 5, 16, 23]
    houses = ''.join(
        f'<g class="obj" onClick="objClick(\'HOUSE\',\'0:{index}\')">'
        f'<text x="1" y="1" text-anchor="start">{house_degrees[index]}</text>'
        f'<text x="1" y="2" data-t="#CUSPID-0-{index}" text-anchor="end">{letter}</text></g>'
        for index, letter in enumerate(house_letters))

    def planet(index, longitude, retrograde=False):
        theta = (longitude - ascendant + 180) * 3.141592653589793 / 180
        cx = 400 + 248.5 * math.cos(theta)
        cy = 400 - 248.5 * math.sin(theta)
        retro_text = '<text x="1" y="3" text-anchor="start">R</text>' if retrograde else ''
        return (f'<circle cx="{cx}" cy="{cy}" fill="#BB0" r="3"></circle>'
                f'<g class="obj" data-t="#PLANET-0-{index}" onClick="objClick(\'PLANET\',\'0:{index}\')">'
                f'<text x="1" y="1" text-anchor="end">n</text>'
                f'<text x="1" y="2" text-anchor="start">1</text>'
                f'{retro_text}</g>')

    return f'''<div class="title">Алеся    <div class="print">Sotis</div></div>
<div class="chart-info-one"><div>02.12.2026 (ср)</div><div>22:33 GMT +03</div><div>27E34</div><div>53N54</div></div>
<svg data-nil="320">{houses}{planet(0, 250.63)}{planet(6, 8, True)}
<g class="asp"><path data-t="Тригон (120) Солнце &#60;&#62; Сатурн (2&deg;38&prime;22&Prime;)"></path></g>
<text data-t="Натал: &lt;b&gt;Алеся (w)&lt;/b&gt;, 02.12.2026 22:33:14 (+03:00), &lt;span title=&#039;Минск, BY&#039;&gt;Минск&lt;/span&gt;, 53N54, 27E34"></text></svg>'''


def test_parses_sotis_horary_chart_time_place_houses_planets_and_aspects():
    chart = agent.parse_sotis_horary(
        sotis_horary_fixture(), 'https://sotis-online.ru/?chr=dt:20261202223314')
    assert chart['date'] == '2026-12-02'
    assert chart['time'] == '22:33:14'
    assert chart['timezone'] == 3
    assert chart['place'] == 'Минск, BY'
    assert chart['latitude'] == 53.9
    assert abs(chart['longitude'] - 27.56667) < 0.0001
    assert len(chart['houses']) == 12
    assert chart['houses'][0]['sign'] == 'Лев'
    assert chart['houses'][0]['degree'] == 20
    sun = next(planet for planet in chart['planets'] if planet['name'] == 'Солнце')
    assert sun['sign'] == 'Стрелец'
    assert abs(sun['degree'] - 10.63) < 0.2
    assert sun['house'] == 4
    saturn = next(planet for planet in chart['planets'] if planet['name'] == 'Сатурн')
    assert saturn['sign'] == 'Овен'
    assert saturn['retrograde'] is True
    assert saturn['house'] == 9
    assert chart['aspects'][0] == {
        'type': 'Тригон', 'angle': 120, 'planetA': 'Солнце', 'planetB': 'Сатурн',
        'direction': '<>', 'orb': 2.64, 'orbText': '2°38′22″',
    }


def test_enriches_horary_with_local_speeds_and_regiomontanus_houses():
    moment = {'date': '2026-12-02', 'time': '22:33:14', 'timezone': 3}
    speeds = agent.compute_planet_speeds(moment)
    assert 0.9 < speeds['Солнце']['speed'] < 1.1
    assert 12 < speeds['Луна']['speed'] < 15
    assert speeds['Солнце']['motion'] == 'direct'
    assert speeds['Сатурн']['motion'] == 'retrograde'

    regio = agent.compute_regiomontanus_houses(
        {**moment, 'latitude': 53.9, 'longitude': 27.5667})
    assert regio['housesSystem'] == 'Региомонтан'
    assert len(regio['houses']) == 12
    assert abs(regio['ascendant'] - 140.94) < 0.1
    assert abs(regio['midheaven'] - 34.81) < 0.1
    assert abs(((regio['houses'][0]['longitude'] + 180) % 360) - regio['houses'][6]['longitude']) < 0.01
    assert abs(((regio['houses'][9]['longitude'] + 180) % 360) - regio['houses'][3]['longitude']) < 0.01
    assert agent.compute_regiomontanus_houses(
        {**moment, 'latitude': None, 'longitude': None}) is None

    chart = agent.parse_sotis_horary(
        sotis_horary_fixture(), 'https://sotis-online.ru/?chr=dt:20261202223314')
    sun = next(planet for planet in chart['planets'] if planet['name'] == 'Солнце')
    assert isinstance(sun['speed'], (int, float))
    assert sun['motion'] == 'direct'
    assert abs(sun['degreesToSignEnd'] - (30 - sun['degree'])) < 0.01
    assert isinstance(sun['daysToIngress'], (int, float))
    assert len(chart['regiomontanus']['houses']) == 12


def test_determines_void_of_course_moon_by_applying_major_aspects():
    chart = {
        'planets': [
            {'name': 'Луна', 'sign': 'Дева', 'degree': 10, 'speed': 13, 'daysToIngress': 1.54},
            {'name': 'Сатурн', 'sign': 'Скорпион', 'degree': 10, 'speed': 0.05},
        ],
        'aspects': [{'type': 'Тригон', 'angle': 120, 'planetA': 'Луна',
                     'planetB': 'Сатурн', 'direction': '><', 'orb': 2}],
    }
    applying = agent.assess_moon_void_of_course(chart)
    assert applying['voidOfCourse'] is False
    assert applying['effective'] is False
    assert applying['applyingAspects'][0]['planet'] == 'Сатурн'

    separating = agent.assess_moon_void_of_course(
        {**chart, 'aspects': [{**chart['aspects'][0], 'direction': '<>'}]})
    assert separating['voidOfCourse'] is True
    assert separating['effective'] is True

    too_late = agent.assess_moon_void_of_course({
        **chart,
        'planets': [
            {'name': 'Луна', 'sign': 'Дева', 'degree': 29.9, 'speed': 13, 'daysToIngress': 0.01},
            chart['planets'][1],
        ],
    })
    assert too_late['voidOfCourse'] is True
    assert too_late['effective'] is True

    exempt = agent.assess_moon_void_of_course({
        **chart,
        'planets': [{**chart['planets'][0], 'sign': 'Телец'}, chart['planets'][1]],
        'aspects': [],
    })
    assert exempt['voidOfCourse'] is True
    assert exempt['signExempt'] is True
    assert exempt['effective'] is False


def test_builds_sotis_link_from_manual_horary_data():
    link = agent.horary_link_from_request(
        {'date': '2026-12-05', 'time': '12:00', 'latitude': 55.75,
         'longitude': 37.62, 'timezone': 3})
    parsed = urlsplit(link)
    query = parse_qs(parsed.query)
    assert parsed.hostname == 'sotis-online.ru'
    assert query['opt'] == ['scr:Horary2']
    assert 'dt:20261205120000' in query['chr'][0]
    assert 'lat:55.75' in query['chr'][0]
    assert 'lon:37.62' in query['chr'][0]
    assert 'gmt:+03:00' in query['chr'][0]
    with pytest.raises(ValueError):
        agent.horary_link_from_request(
            {'date': '2026-12-05', 'time': '12:00', 'latitude': 200,
             'longitude': 37.62, 'timezone': 3})


def test_rejects_non_sotis_links_and_links_without_date():
    with pytest.raises(ValueError, match='sotis'):
        agent.horary_date_from_link('https://example.com/?chr=dt:20261202223314')
    assert agent.horary_date_from_link(
        'https://sotis-online.ru/?chr=sx:w;cid:1&opt=scr:Horary2') is None
    assert agent.horary_date_from_link(
        'https://sotis-online.ru/?chr=dt:20261202223314&opt=scr:Horary2')['date'] == '2026-12-02'


def test_saves_horary_in_horror_and_does_not_request_sotis_again(tmp_path):
    calls = []

    def fetch_impl(url, **kwargs):
        calls.append(url)
        assert 'sotis-online.ru' in url
        return response(sotis_horary_fixture())

    input_data = {
        'action': 'horary',
        'client': {'firstName': 'Алеся', 'lastName': 'Зяцц'},
        'link': 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2',
        'question': 'Стоит ли соглашаться на предложение?',
    }
    first = agent.run_horary(input_data, vault=str(tmp_path), fetch_impl=fetch_impl)
    assert first['status'] == 'ok'
    assert len(calls) == 1
    assert first['files']['note'] == os.path.join(
        str(tmp_path), 'Clients', 'alesya-zyatsts', 'Horror', '2026-12-02-2233-Хорар.md')
    assert first['files']['snapshot'] == os.path.join(
        str(tmp_path), 'Clients', 'alesya-zyatsts', 'raw', 'horary-2026-12-02-2233.json')
    note = Path(first['files']['note']).read_text(encoding='utf-8')
    assert note.startswith('---\ntype: horary')
    assert 'question: "Стоит ли соглашаться на предложение?"' in note
    assert 'Солнце' in note
    assert 'Тригон' in note
    raw = json.loads(Path(first['files']['snapshot']).read_text(encoding='utf-8'))
    assert len(raw['chart']['planets']) == 2
    second = agent.run_horary(input_data, vault=str(tmp_path), fetch_impl=fetch_impl)
    assert second['status'] == 'existing'
    assert len(calls) == 1


def test_requires_confirmation_to_replace_conflicting_horary(tmp_path):
    calls = []

    def fetch_impl(url, **kwargs):
        calls.append(url)
        return response(sotis_horary_fixture())

    base = {
        'action': 'horary',
        'client': {'firstName': 'Алеся', 'lastName': 'Зяцц'},
        'link': 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2',
    }
    agent.run_horary({**base, 'question': 'Первый вопрос'}, vault=str(tmp_path), fetch_impl=fetch_impl)
    conflict = agent.run_horary({**base, 'question': 'Другой вопрос'},
                                vault=str(tmp_path), fetch_impl=fetch_impl)
    assert conflict['status'] == 'confirmation_required'
    assert conflict['reason'] == 'conflict'
    assert len(calls) == 1
    replaced = agent.run_horary({**base, 'question': 'Другой вопрос', 'cacheAction': 'replace'},
                                vault=str(tmp_path), fetch_impl=fetch_impl)
    assert replaced['status'] == 'ok'
    assert len(calls) == 2
    assert 'Другой вопрос' in Path(replaced['files']['note']).read_text(encoding='utf-8')
    assert replaced['backup']


def test_supports_fractional_timezones_in_link_and_chart():
    link = agent.horary_link_from_request(
        {'date': '2026-12-05', 'time': '12:00', 'latitude': 28.6139,
         'longitude': 77.209, 'timezone': 5.5})
    assert 'gmt:+05:30' in parse_qs(urlsplit(link).query)['chr'][0]
    link = agent.horary_link_from_request(
        {'date': '2026-12-05', 'time': '08:30', 'latitude': 40.7,
         'longitude': -74, 'timezone': -5})
    assert 'gmt:-05:00' in parse_qs(urlsplit(link).query)['chr'][0]
    chart = agent.parse_sotis_horary(
        sotis_horary_fixture().replace('GMT +03', 'GMT +05:30').replace('+03:00', '+05:30'),
        'https://sotis-online.ru/?chr=dt:20261202223314')
    assert chart['timezone'] == 5.5


def test_accepts_sotis_link_without_scheme_and_upgrades_it_to_https():
    assert agent.horary_date_from_link(
        'sotis-online.ru/?chr=dt:20261202223314&opt=scr:Horary2')['date'] == '2026-12-02'
    normalized = agent.sotis_url('http://sotis-online.ru/?chr=dt:20261202223314')
    assert normalized.startswith('https://')
    with pytest.raises(ValueError, match='sotis'):
        agent.sotis_url('https://sotis-online.com.evil.example/?chr=dt:20261202223314')


def test_finds_client_by_name_and_warns_about_similar_name(tmp_path):
    directory = tmp_path / 'Clients' / 'alesya-zayats' / 'Transits'
    directory.mkdir(parents=True)
    (directory / '2026-12-04-Транзиты.md').write_text(
        '---\ntype: transits\nclient: "Алеся Заяц"\n---\n', encoding='utf-8')
    assert agent.list_clients(str(tmp_path)) == [{'slug': 'alesya-zayats', 'name': 'Алеся Заяц'}]
    resolved = agent.resolve_client(str(tmp_path), 'Алеся', 'Заяц')
    assert resolved['slug'] == 'alesya-zayats'
    assert resolved['isNew'] is False
    similar = agent.resolve_client(str(tmp_path), 'Алеся', 'Зяцц')
    assert similar['isNew'] is True
    assert [client['slug'] for client in similar['similar']] == ['alesya-zayats']
    assert agent.resolve_client(str(tmp_path), None, None, 'alesya-zayats')['slug'] == 'alesya-zayats'
    with pytest.raises(ValueError, match='не найден'):
        agent.resolve_client(str(tmp_path), None, None, 'net-takogo')


def test_saves_horary_decoding_and_protects_it_from_overwrite(tmp_path):
    directory = tmp_path / 'Clients' / 'ivan-ivanov' / 'Horror'
    directory.mkdir(parents=True)
    fingerprint = 'a' * 64
    (directory / '2026-12-02-2233-Хорар.md').write_text(
        '---\ntype: horary\ndate: "2026-12-02"\ntime: "22:33:14"\n'
        'client: "Иван Иванов"\nquestion: "Стоит ли соглашаться?"\n'
        f'request_fingerprint: "{fingerprint}"\n---\n', encoding='utf-8')
    input_data = {
        'action': 'horary_decoding',
        'client': {'firstName': 'Иван', 'lastName': 'Иванов'},
        'date': '2026-12-02',
        'time': '22:33',
        'body': '## 1. Прямой ответ\n\nДа.\n\n'
                '## 2. Сигнификаторы и радикальность\n\nКарта радикальна.',
    }
    first = agent.run_horary_decoding(input_data, vault=str(tmp_path))
    assert first['status'] == 'ok'
    assert first['sources']['note'] == 'created'
    assert first['files']['note'] == str(directory / '2026-12-02-2233-Расшифровка.md')
    note = Path(first['files']['note']).read_text(encoding='utf-8')
    assert note.startswith('---\ntype: horary-decoding')
    assert 'client: "Иван Иванов"' in note
    assert 'source: "[[2026-12-02-2233-Хорар]]"' in note
    assert f'request_fingerprint: "{fingerprint}"' in note
    assert '## 1. Прямой ответ' in note

    second = agent.run_horary_decoding(input_data, vault=str(tmp_path))
    assert second['status'] == 'existing'
    assert second['reason'] == 'match'

    Path(first['files']['note']).write_text(note.replace(fingerprint, 'b' * 64), encoding='utf-8')
    conflict = agent.run_horary_decoding(input_data, vault=str(tmp_path))
    assert conflict['status'] == 'confirmation_required'
    assert conflict['reason'] == 'conflict'

    replaced = agent.run_horary_decoding({**input_data, 'cacheAction': 'replace'}, vault=str(tmp_path))
    assert replaced['status'] == 'ok'
    assert replaced['sources']['note'] == 'replaced'
    assert replaced['backup']
    assert 'b' * 64 in Path(replaced['backup'], '2026-12-02-2233-Расшифровка.md').read_text(encoding='utf-8')


def test_horary_reuses_existing_client_folder_after_confirmation(tmp_path):
    directory = tmp_path / 'Clients' / 'alesya-zayats' / 'Transits'
    directory.mkdir(parents=True)
    (directory / '2026-12-04-Транзиты.md').write_text(
        '---\ntype: transits\nclient: "Алеся Заяц"\n---\n', encoding='utf-8')
    link = 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2'
    calls = []

    def fetch_impl(url, **kwargs):
        calls.append(url)
        return response(sotis_horary_fixture())

    input_data = {'action': 'horary', 'client': {'firstName': 'Алеся', 'lastName': 'Зяцц'}, 'link': link}
    pending = agent.run_horary(input_data, vault=str(tmp_path), fetch_impl=fetch_impl)
    assert pending['status'] == 'confirmation_required'
    assert pending['reason'] == 'new_client'
    assert pending['candidates'] == [{'slug': 'alesya-zayats', 'name': 'Алеся Заяц'}]
    assert len(calls) == 0
    result = agent.run_horary(
        {**input_data, 'client': {**input_data['client'], 'slug': 'alesya-zayats'}},
        vault=str(tmp_path), fetch_impl=fetch_impl)
    assert result['status'] == 'ok'
    assert len(calls) == 1
    assert result['files']['client'] == os.path.join(str(tmp_path), 'Clients', 'alesya-zayats')
    assert 'client: "Алеся Заяц"' in Path(result['files']['note']).read_text(encoding='utf-8')
    created = agent.run_horary({**input_data, 'confirmNewClient': True},
                                vault=str(tmp_path), fetch_impl=fetch_impl)
    assert created['files']['client'] == os.path.join(str(tmp_path), 'Clients', 'alesya-zyatsts')
