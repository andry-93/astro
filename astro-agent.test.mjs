import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import os from 'node:os';
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import LZString from 'lz-string';
import * as agent from './astro-agent.mjs';

test('транслитерирует имя и фамилию в безопасное имя папки клиента', () => {
  assert.equal(agent.clientSlug('Иван', 'Иванов'), 'ivan-ivanov');
});

test('размещает исходные ответы и заметку в папках клиента', () => {
  const base = path.join('/vault', 'Clients', 'ivan-ivanov');
  assert.deepEqual(agent.transitPaths('/vault', 'ivan-ivanov', '2026-11-30'), {
    client: base,
    snapshot: path.join(base, 'raw', 'transits-2026-11-30.json'),
    intervals: path.join(base, 'raw', 'transits-2026-11-30-intervals.json'),
    interpretations: path.join(base, 'raw', 'transits-2026-11-30-interpretations.json'),
    note: path.join(base, 'Transits', '2026-11-30-Транзиты.md'),
  });
});

test('не позволяет выйти из папки хранилища через имя клиента или дату', () => {
  assert.throws(() => agent.transitPaths('/vault', '../other', '2026-11-30'));
  assert.throws(() => agent.transitPaths('/vault', 'ivan-ivanov', '../other'));
  assert.throws(() => agent.transitPaths('/vault', 'ivan-ivanov', '2026-02-30'));
});

test('сохраняет исходный JSON и повторно использует его без запроса', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const file = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30').snapshot;
  const raw = '{\n  "result": [1, 2]\n}\n';
  let calls = 0;
  const fetchRaw = async () => { calls += 1; return raw; };
  const first = await agent.getOrFetchRaw(file, fetchRaw);
  const second = await agent.getOrFetchRaw(file, fetchRaw);
  assert.equal(first.source, 'api');
  assert.equal(second.source, 'cache');
  assert.equal(calls, 1);
  assert.equal(await readFile(file, 'utf8'), raw);
  assert.deepEqual(second.value, { result: [1, 2] });
});

test('отпечаток параметров не зависит от порядка ключей и различает время транзита', () => {
  const one = { natal: { date: '2000-01-01' }, transit: { date: '2026-11-30', time: '12:00' } };
  const same = { transit: { time: '12:00', date: '2026-11-30' }, natal: { date: '2000-01-01' } };
  const other = { ...one, transit: { ...one.transit, time: '13:00' } };
  assert.match(agent.requestFingerprint(one), /^[a-f0-9]{64}$/);
  assert.equal(agent.requestFingerprint(one), agent.requestFingerprint(same));
  assert.notEqual(agent.requestFingerprint(one), agent.requestFingerprint(other));
});

test('не считает кэш совпадающим при неизвестных или изменённых параметрах', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const files = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30');
  const fingerprint = 'a'.repeat(64);
  assert.equal(await agent.checkCache(files, fingerprint), 'missing');
  await mkdir(path.dirname(files.snapshot), { recursive: true });
  await writeFile(files.snapshot, '{}');
  assert.equal(await agent.checkCache(files, fingerprint), 'unknown');
  await mkdir(path.dirname(files.note), { recursive: true });
  await writeFile(files.note, `---\nrequest_fingerprint: "${fingerprint}"\n---\n`);
  assert.equal(await agent.checkCache(files, fingerprint), 'match');
  assert.equal(await agent.checkCache(files, 'b'.repeat(64)), 'conflict');
});

test('создаёт читаемую заметку с YAML, планетами, аспектами и безопасными интерпретациями', () => {
  const source = { datetime: '2000-01-01T09:00:27Z', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus', place: 'Город' };
  const note = agent.renderTransitNote({
    client: 'Иван Иванов',
    date: '2026-11-30',
    fingerprint: 'a'.repeat(64),
    snapshot: { success: true, data: {
      natal: { sourceData: source },
      transit: { sourceData: source, result: { snapshot: {
        transitingPlanets: [{ name: 'Sun', longitude: 5, isRetrograde: false }, { name: 'Mars', longitude: 35, isRetrograde: false }],
        crossPlanetAspects: [{ planetA: 'Sun', planetB: 'Moon', aspectType: 'Trine', orb: 0.5 }],
        crossPlanetToCuspAspects: [],
      } } },
    } },
    intervals: { success: true, data: { cycles: [] } },
    interpretations: { success: true, data: { items: [{ category: 'planet-in-sign', planet: 'Sun', sign: 'Aries', text: '<script>alert(1)</script>' }] } },
  });
  assert.match(note, /^---\ntype: transits\n/);
  assert.match(note, /request_fingerprint: "a{64}"/);
  assert.match(note, /2000-01-01 12:00:27/);
  assert.match(note, /## Положения планет/);
  assert.match(note, /Солнце/);
  assert.match(note, /Телец, 5\.00°/);
  assert.match(note, /## Аспекты/);
  assert.match(note, /&lt;script&gt;/);
  assert.doesNotMatch(note, /<script>/);
});

test('восстанавливает исходный запрос из сжатой ссылки Astrodoc', () => {
  const request = { natal: { date: '2000-01-01' }, transit: { date: '2026-11-30' } };
  const encoded = LZString.compressToEncodedURIComponent(JSON.stringify({ request, metadata: { version: 1 } }));
  assert.deepEqual(agent.requestFromLink(`https://astrodoc.pro/transity-raschet/decoding?r=${encoded}`), request);
  assert.throws(() => agent.requestFromLink(`https://example.com/transity-raschet/decoding?r=${encoded}`));
  assert.throws(() => agent.requestFromLink('https://astrodoc.pro/transity-raschet/decoding'));
});

test('формирует запрос периодов из ответа расчёта с учётом часового пояса', () => {
  const snapshot = { data: {
    natal: { sourceData: { datetime: '2000-01-01T23:30:00Z', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus', place: 'Место', name: 'Имя' } },
    transit: { sourceData: { datetime: '2026-11-30T23:30:00Z', timezone: 5.5, latitude: 11, longitude: 21, hsys: 'Placidus', place: 'Город', name: 'Событие' } },
  } };
  assert.deepEqual(agent.intervalRequest(snapshot), {
    natal: { date: '2000-01-02', time: '02:30', place: 'Место', name: 'Имя', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' },
    transit: { date: '2026-12-01', time: '05:00', place: 'Город', timezone: 5.5, latitude: 11, longitude: 21, hsys: 'Placidus' },
  });
});

test('сохраняет секунды местного времени при запросе периодов', () => {
  const source = { datetime: '2000-01-01T23:30:27Z', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus', place: 'Город' };
  const snapshot = { data: { natal: { sourceData: source }, transit: { sourceData: source } } };
  const request = agent.intervalRequest(snapshot);
  assert.equal(request.natal.time, '02:30:27');
  assert.equal(request.transit.time, '02:30:27');
});

test('подбирает интерпретации положения и аспектов с учётом перехода через 360 градусов', () => {
  const snapshot = { data: {
    natal: { result: { houses: { houses: [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320] } } },
    transit: { result: { snapshot: {
      transitingPlanets: [{ name: 'Sun', longitude: 5 }],
      crossPlanetAspects: [{ planetA: 'Sun', planetB: 'Moon', aspectType: 'Trine' }],
      crossPlanetToCuspAspects: [{ planet: 'Sun', cusp: 1, aspectType: 'Conjunction' }],
    } } },
  } };
  assert.deepEqual(agent.dictionaryRequest(snapshot), { chart: 'transit', items: [
    { category: 'planet-in-sign', planet: 'Sun', sign: 'Aries' },
    { category: 'planet-in-house', planet: 'Sun', house: 1 },
    { category: 'planet-aspect', planetA: 'Sun', aspect: 'Trine', planetB: 'Moon' },
    { category: 'house-aspect', planet: 'Sun', aspect: 'Conjunction', house: 1 },
  ] });
});

test('получает три ответа, создаёт заметку и при повторе не вызывает API', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', place: 'Город', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const input = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } } };
  const source = { datetime: '2000-01-01T09:00:00Z', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus', place: 'Город' };
  const snapshot = { success: true, data: {
    natal: { sourceData: source, result: { houses: { houses: [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320] } } },
    transit: { sourceData: source, result: { snapshot: { transitingPlanets: [{ name: 'Sun', longitude: 5 }], crossPlanetAspects: [], crossPlanetToCuspAspects: [] } } },
  } };
  const responses = {
    snapshot: JSON.stringify(snapshot),
    intervals: '{"success":true,"data":{"cycles":[]}}',
    interpretations: '{"success":true,"data":{"items":[]}}',
  };
  const calls = [];
  const post = async (endpoint) => { calls.push(endpoint); return responses[endpoint]; };
  const first = await agent.runTransit(input, { vault, post });
  const second = await agent.runTransit(input, { vault, post });
  assert.equal(first.status, 'ok');
  assert.equal(second.status, 'ok');
  assert.deepEqual(calls, ['snapshot', 'intervals', 'interpretations']);
  assert.equal(await readFile(first.files.snapshot, 'utf8'), responses.snapshot);
  assert.match(await readFile(first.files.note, 'utf8'), /# Транзиты на 2026-11-30/);
});

test('отправляет JSON только в известные API и отклоняет ошибочный ответ', async () => {
  const raw = '{"success":true,"data":{"cycles":[]}}';
  const fetchImpl = async (url, options) => {
    assert.equal(url, 'https://astrodoc.pro/api/astro/transit/intervals');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers['content-type'], 'application/json');
    assert.deepEqual(JSON.parse(options.body), { example: true });
    return new Response(raw, { status: 201 });
  };
  assert.equal(await agent.postAstro('intervals', { example: true }, fetchImpl), raw);
  await assert.rejects(agent.postAstro('unknown', {}, fetchImpl));
  await assert.rejects(agent.postAstro('snapshot', {}, async () => new Response('{"success":false}', { status: 200 })));
});

test('не отправляет запрос, если отсутствуют координаты или указано неверное время', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const base = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } } };
  const options = { vault, post: async () => assert.fail('API не должен вызываться') };
  await assert.rejects(agent.runTransit({ ...base, request: { ...base.request, natal: { ...point, latitude: undefined } } }, options), /широт/i);
  await assert.rejects(agent.runTransit({ ...base, request: { ...base.request, transit: { ...point, time: '25:00' } } }, options), /врем/i);
});

test('при конфликте спрашивает и по выбору использует старый кэш без API', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const input = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } } };
  const files = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30');
  await mkdir(path.dirname(files.snapshot), { recursive: true });
  await mkdir(path.dirname(files.note), { recursive: true });
  await writeFile(files.snapshot, '{"old":true}');
  await writeFile(files.note, `---\nrequest_fingerprint: "${'b'.repeat(64)}"\n---\nМоя заметка\n`);
  const options = { vault, post: async () => assert.fail('API не должен вызываться') };
  assert.equal((await agent.runTransit(input, options)).status, 'confirmation_required');
  assert.equal((await agent.runTransit({ ...input, cacheAction: 'use_existing' }, options)).status, 'existing');
  assert.equal(await readFile(files.snapshot, 'utf8'), '{"old":true}');
  assert.match(await readFile(files.note, 'utf8'), /Моя заметка/);
});

test('после подтверждения продолжает неполный кэш без повторного расчёта', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', place: 'Город', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const input = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } } };
  const files = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30');
  const source = { datetime: '2000-01-01T09:00:00Z', ...point };
  const snapshot = { success: true, data: {
    natal: { sourceData: source, result: { houses: { houses: [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320] } } },
    transit: { sourceData: source, result: { snapshot: { transitingPlanets: [{ name: 'Sun', longitude: 5 }], crossPlanetAspects: [], crossPlanetToCuspAspects: [] } } },
  } };
  await mkdir(path.dirname(files.snapshot), { recursive: true });
  await writeFile(files.snapshot, JSON.stringify(snapshot));
  const calls = [];
  const post = async (endpoint) => { calls.push(endpoint); return JSON.stringify({ success: true, data: endpoint === 'intervals' ? { cycles: [] } : { items: [] } }); };
  assert.equal((await agent.runTransit(input, { vault, post })).status, 'confirmation_required');
  assert.equal((await agent.runTransit({ ...input, cacheAction: 'resume' }, { vault, post })).status, 'ok');
  assert.deepEqual(calls, ['intervals', 'interpretations']);
});

test('не начинает запрос, если заметка уже существует, а исходного кэша нет', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const input = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } } };
  const files = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30');
  await mkdir(path.dirname(files.note), { recursive: true });
  await writeFile(files.note, 'Моя заметка');
  const result = await agent.runTransit(input, { vault, post: async () => assert.fail('API не должен вызываться') });
  assert.equal(result.status, 'confirmation_required');
  assert.equal(result.reason, 'note_exists');
  assert.equal(await readFile(files.note, 'utf8'), 'Моя заметка');
});

test('после подтверждения сохраняет прежние файлы и заменяет конфликтующий кэш', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-test-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const point = { date: '2000-01-01', time: '12:00', place: 'Город', timezone: 3, latitude: 10, longitude: 20, hsys: 'Placidus' };
  const input = { client: { firstName: 'Иван', lastName: 'Иванов' }, request: { natal: point, transit: { ...point, date: '2026-11-30' } }, cacheAction: 'replace' };
  const files = agent.transitPaths(vault, 'ivan-ivanov', '2026-11-30');
  await mkdir(path.dirname(files.snapshot), { recursive: true });
  await mkdir(path.dirname(files.note), { recursive: true });
  await writeFile(files.snapshot, '{"old":true}');
  await writeFile(files.note, `---\nrequest_fingerprint: "${'b'.repeat(64)}"\n---\nМоя заметка\n`);
  const source = { datetime: '2000-01-01T09:00:00Z', ...point };
  const snapshot = { success: true, data: {
    natal: { sourceData: source, result: { houses: { houses: [350, 20, 50, 80, 110, 140, 170, 200, 230, 260, 290, 320] } } },
    transit: { sourceData: source, result: { snapshot: { transitingPlanets: [{ name: 'Sun', longitude: 5 }], crossPlanetAspects: [], crossPlanetToCuspAspects: [] } } },
  } };
  const post = async (endpoint) => JSON.stringify(endpoint === 'snapshot' ? snapshot : { success: true, data: endpoint === 'intervals' ? { cycles: [] } : { items: [] } });
  const result = await agent.runTransit(input, { vault, post });
  assert.equal(result.status, 'ok');
  assert.equal(JSON.parse(await readFile(files.snapshot, 'utf8')).success, true);
  const [backup] = await readdir(path.join(files.client, '.history'));
  assert.equal(await readFile(path.join(files.client, '.history', backup, path.basename(files.snapshot)), 'utf8'), '{"old":true}');
  assert.match(await readFile(path.join(files.client, '.history', backup, path.basename(files.note)), 'utf8'), /Моя заметка/);
});

test('ищет населённые пункты и возвращает данные для выбора места', async () => {
  const fetchImpl = async (url) => {
    assert.equal(url.origin, 'https://astrodoc.pro');
    assert.equal(url.pathname, '/api/locality/search');
    assert.equal(url.searchParams.get('name'), 'Москва');
    return new Response(JSON.stringify({ success: true, data: [{
      geonameid: 1, asciiname_ru: 'Москва', latitude: '55.75', longitude: '37.62', time_zone: 'Europe/Moscow',
      country_data: { name_ru: 'Россия' }, admin1_data: { asciiname_ru: 'Москва' },
    }] }), { status: 200 });
  };
  assert.deepEqual(await agent.searchLocalities('Москва', fetchImpl), [{
    id: 1, name: 'Москва', country: 'Россия', region: 'Москва', latitude: 55.75, longitude: 37.62, timeZone: 'Europe/Moscow',
  }]);
  await assert.rejects(agent.searchLocalities('a', fetchImpl), /символ/i);
});

test('определяет исторический UTC-offset и обнаруживает перевод часов', () => {
  assert.deepEqual(agent.utcOffsets('Europe/Moscow', '2000-01-15', '12:00'), [3]);
  assert.deepEqual(agent.utcOffsets('Europe/Moscow', '2000-07-15', '12:00'), [4]);
  assert.deepEqual(agent.utcOffsets('America/New_York', '2024-11-03', '01:30'), [-5, -4]);
  assert.deepEqual(agent.utcOffsets('America/New_York', '2024-03-10', '02:30'), []);
  assert.throws(() => agent.utcOffsets(undefined, '2000-01-15', '12:00'), /пояс/i);
});

test('командный интерфейс предоставляет расчёт UTC-offset без запроса транзита', () => {
  const input = JSON.stringify({ action: 'utc_offsets', timeZone: 'Europe/Moscow', date: '2000-01-15', time: '12:00' });
  const result = spawnSync(process.execPath, ['astro-agent.mjs'], { input, encoding: 'utf8' });
  assert.equal(result.status, 0);
  assert.deepEqual(JSON.parse(result.stdout), { status: 'ok', offsets: [3] });
});

test('командный интерфейс сообщает об ошибке JSON без раскрытия ввода', () => {
  const result = spawnSync(process.execPath, ['astro-agent.mjs'], { input: 'личная-строка', encoding: 'utf8' });
  assert.equal(result.status, 1);
  assert.equal(JSON.parse(result.stdout).status, 'error');
  assert.doesNotMatch(result.stdout, /личная-строка/);
});

function sotisHoraryFixture() {
  const ascendant = 140;
  const houseLetters = ['G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R'];
  const houseDegrees = [20, 9, 3, 5, 16, 23, 20, 9, 3, 5, 16, 23];
  const houses = houseLetters.map((letter, index) =>
    `<g class="obj" onClick="objClick('HOUSE','0:${index}')"><text x="1" y="1" text-anchor="start">${houseDegrees[index]}</text><text x="1" y="2" data-t="#CUSPID-0-${index}" text-anchor="end">${letter}</text></g>`).join('');
  const planet = (index, longitude, retrograde = false) => {
    const theta = (longitude - ascendant + 180) * Math.PI / 180;
    const cx = 400 + 248.5 * Math.cos(theta);
    const cy = 400 - 248.5 * Math.sin(theta);
    return `<circle cx="${cx}" cy="${cy}" fill="#BB0" r="3"></circle><g class="obj" data-t="#PLANET-0-${index}" onClick="objClick('PLANET','0:${index}')"><text x="1" y="1" text-anchor="end">n</text><text x="1" y="2" text-anchor="start">1</text>${retrograde ? '<text x="1" y="3" text-anchor="start">R</text>' : ''}</g>`;
  };
  return `<div class="title">Алеся    <div class="print">Sotis</div></div>
<div class="chart-info-one"><div>02.12.2026 (ср)</div><div>22:33 GMT +03</div><div>27E34</div><div>53N54</div></div>
<svg data-nil="320">${houses}${planet(0, 250.63)}${planet(6, 8, true)}
<g class="asp"><path data-t="Тригон (120) Солнце &#60;&#62; Сатурн (2&deg;38&prime;22&Prime;)"></path></g>
<text data-t="Натал: &lt;b&gt;Алеся (w)&lt;/b&gt;, 02.12.2026 22:33:14 (+03:00), &lt;span title=&#039;Минск, BY&#039;&gt;Минск&lt;/span&gt;, 53N54, 27E34"></text></svg>`;
}

test('разбирает хорарную карту Sotis: время, место, дома, планеты и аспекты', () => {
  const chart = agent.parseSotisHorary(sotisHoraryFixture(), 'https://sotis-online.ru/?chr=dt:20261202223314');
  assert.equal(chart.date, '2026-12-02');
  assert.equal(chart.time, '22:33:14');
  assert.equal(chart.timezone, 3);
  assert.equal(chart.place, 'Минск, BY');
  assert.equal(chart.latitude, 53.9);
  assert.ok(Math.abs(chart.longitude - 27.56667) < 0.0001);
  assert.equal(chart.houses.length, 12);
  assert.equal(chart.houses[0].sign, 'Лев');
  assert.equal(chart.houses[0].degree, 20);
  const sun = chart.planets.find((planet) => planet.name === 'Солнце');
  assert.equal(sun.sign, 'Стрелец');
  assert.ok(Math.abs(sun.degree - 10.63) < 0.2);
  assert.equal(sun.house, 4);
  const saturn = chart.planets.find((planet) => planet.name === 'Сатурн');
  assert.equal(saturn.sign, 'Овен');
  assert.equal(saturn.retrograde, true);
  assert.equal(saturn.house, 9);
  assert.deepEqual(chart.aspects[0], {
    type: 'Тригон', angle: 120, planetA: 'Солнце', planetB: 'Сатурн',
    direction: '<>', orb: 2.64, orbText: '2°38′22″',
  });
});

test('дополняет хорар локальными скоростями планет и сеткой Региомонтануса', () => {
  const moment = { date: '2026-12-02', time: '22:33:14', timezone: 3 };
  const speeds = agent.computePlanetSpeeds(moment);
  assert.ok(speeds['Солнце'].speed > 0.9 && speeds['Солнце'].speed < 1.1);
  assert.ok(speeds['Луна'].speed > 12 && speeds['Луна'].speed < 15);
  assert.equal(speeds['Солнце'].motion, 'direct');
  assert.equal(speeds['Сатурн'].motion, 'retrograde');

  const regio = agent.computeRegiomontanusHouses({ ...moment, latitude: 53.9, longitude: 27.5667 });
  assert.equal(regio.housesSystem, 'Региомонтан');
  assert.equal(regio.houses.length, 12);
  assert.ok(Math.abs(regio.ascendant - 140.94) < 0.1);
  assert.ok(Math.abs(regio.midheaven - 34.81) < 0.1);
  assert.ok(Math.abs(((regio.houses[0].longitude + 180) % 360) - regio.houses[6].longitude) < 0.01);
  assert.ok(Math.abs(((regio.houses[9].longitude + 180) % 360) - regio.houses[3].longitude) < 0.01);
  assert.equal(agent.computeRegiomontanusHouses({ ...moment, latitude: null, longitude: null }), null);

  const chart = agent.parseSotisHorary(sotisHoraryFixture(), 'https://sotis-online.ru/?chr=dt:20261202223314');
  const sun = chart.planets.find((planet) => planet.name === 'Солнце');
  assert.ok(Number.isFinite(sun.speed));
  assert.equal(sun.motion, 'direct');
  assert.ok(Math.abs(sun.degreesToSignEnd - (30 - sun.degree)) < 0.01);
  assert.ok(Number.isFinite(sun.daysToIngress));
  assert.equal(chart.regiomontanus.houses.length, 12);
});

test('определяет Луну без курса по сходящимся мажорным аспектам', () => {
  const chart = {
    planets: [
      { name: 'Луна', sign: 'Дева', degree: 10, speed: 13, daysToIngress: 1.54 },
      { name: 'Сатурн', sign: 'Скорпион', degree: 10, speed: 0.05 },
    ],
    aspects: [{
      type: 'Тригон', angle: 120, planetA: 'Луна', planetB: 'Сатурн', direction: '><', orb: 2,
    }],
  };
  const applying = agent.assessMoonVoidOfCourse(chart);
  assert.equal(applying.voidOfCourse, false);
  assert.equal(applying.effective, false);
  assert.equal(applying.applyingAspects[0].planet, 'Сатурн');

  const separating = agent.assessMoonVoidOfCourse({
    ...chart,
    aspects: [{ ...chart.aspects[0], direction: '<>' }],
  });
  assert.equal(separating.voidOfCourse, true);
  assert.equal(separating.effective, true);

  const tooLate = agent.assessMoonVoidOfCourse({
    ...chart,
    planets: [
      { name: 'Луна', sign: 'Дева', degree: 29.9, speed: 13, daysToIngress: 0.01 },
      chart.planets[1],
    ],
  });
  assert.equal(tooLate.voidOfCourse, true);
  assert.equal(tooLate.effective, true);

  const exempt = agent.assessMoonVoidOfCourse({
    ...chart,
    planets: [
      { ...chart.planets[0], sign: 'Телец' },
      chart.planets[1],
    ],
    aspects: [],
  });
  assert.equal(exempt.voidOfCourse, true);
  assert.equal(exempt.signExempt, true);
  assert.equal(exempt.effective, false);
});

test('формирует ссылку Sotis из ручных данных хорара', () => {
  const link = agent.horaryLinkFromRequest({ date: '2026-12-05', time: '12:00', latitude: 55.75, longitude: 37.62, timezone: 3 });
  const url = new URL(link);
  assert.equal(url.hostname, 'sotis-online.ru');
  assert.equal(url.searchParams.get('opt'), 'scr:Horary2');
  assert.match(url.searchParams.get('chr'), /dt:20261205120000/);
  assert.match(url.searchParams.get('chr'), /lat:55.75/);
  assert.match(url.searchParams.get('chr'), /lon:37.62/);
  assert.match(url.searchParams.get('chr'), /gmt:\+03:00/);
  assert.throws(() => agent.horaryLinkFromRequest({ date: '2026-12-05', time: '12:00', latitude: 200, longitude: 37.62, timezone: 3 }));
});

test('отклоняет ссылки не с Sotis и ссылки без даты', () => {
  assert.throws(() => agent.horaryDateFromLink('https://example.com/?chr=dt:20261202223314'), /sotis/i);
  const noDate = 'https://sotis-online.ru/?chr=sx:w;cid:1&opt=scr:Horary2';
  assert.equal(agent.horaryDateFromLink(noDate), null);
  assert.equal(agent.horaryDateFromLink('https://sotis-online.ru/?chr=dt:20261202223314&opt=scr:Horary2').date, '2026-12-02');
});

test('сохраняет хорар в Horror и при повторе не запрашивает Sotis', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-horary-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  let calls = 0;
  const fetchImpl = async (url) => {
    calls += 1;
    assert.equal(url.hostname, 'sotis-online.ru');
    return new Response(sotisHoraryFixture(), { status: 200, headers: { 'content-type': 'text/html' } });
  };
  const input = {
    action: 'horary',
    client: { firstName: 'Алеся', lastName: 'Зяцц' },
    link: 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2',
    question: 'Стоит ли соглашаться на предложение?',
  };
  const first = await agent.runHorary(input, { vault, fetchImpl });
  assert.equal(first.status, 'ok');
  assert.equal(calls, 1);
  assert.equal(first.files.note, path.join(vault, 'Clients', 'alesya-zyatsts', 'Horror', '2026-12-02-2233-Хорар.md'));
  assert.equal(first.files.snapshot, path.join(vault, 'Clients', 'alesya-zyatsts', 'raw', 'horary-2026-12-02-2233.json'));
  const note = await readFile(first.files.note, 'utf8');
  assert.match(note, /^---\ntype: horary/m);
  assert.match(note, /question: "Стоит ли соглашаться на предложение\?"/);
  assert.match(note, /Солнце/);
  assert.match(note, /Тригон/);
  const raw = JSON.parse(await readFile(first.files.snapshot, 'utf8'));
  assert.equal(raw.chart.planets.length, 2);
  const second = await agent.runHorary(input, { vault, fetchImpl });
  assert.equal(second.status, 'existing');
  assert.equal(calls, 1);
});

test('при конфликте хорара требует подтверждения замены', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-horary-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  let calls = 0;
  const fetchImpl = async () => { calls += 1; return new Response(sotisHoraryFixture(), { status: 200 }); };
  const base = {
    action: 'horary',
    client: { firstName: 'Алеся', lastName: 'Зяцц' },
    link: 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2',
  };
  await agent.runHorary({ ...base, question: 'Первый вопрос' }, { vault, fetchImpl });
  const conflict = await agent.runHorary({ ...base, question: 'Другой вопрос' }, { vault, fetchImpl });
  assert.equal(conflict.status, 'confirmation_required');
  assert.equal(conflict.reason, 'conflict');
  assert.equal(calls, 1);
  const replaced = await agent.runHorary({ ...base, question: 'Другой вопрос', cacheAction: 'replace' }, { vault, fetchImpl });
  assert.equal(replaced.status, 'ok');
  assert.equal(calls, 2);
  assert.match(await readFile(replaced.files.note, 'utf8'), /Другой вопрос/);
  assert.ok(replaced.backup);
});

test('учитывает дробные часовые пояса в ссылке и в карте', () => {
  const link = agent.horaryLinkFromRequest({ date: '2026-12-05', time: '12:00', latitude: 28.6139, longitude: 77.209, timezone: 5.5 });
  assert.match(new URL(link).searchParams.get('chr'), /gmt:\+05:30/);
  assert.match(new URL(agent.horaryLinkFromRequest({ date: '2026-12-05', time: '08:30', latitude: 40.7, longitude: -74, timezone: -5 })).searchParams.get('chr'), /gmt:-05:00/);
  const chart = agent.parseSotisHorary(sotisHoraryFixture().replace('GMT +03', 'GMT +05:30').replace('+03:00', '+05:30'), 'https://sotis-online.ru/?chr=dt:20261202223314');
  assert.equal(chart.timezone, 5.5);
});

test('принимает ссылку Sotis без схемы и переводит её на https', () => {
  assert.equal(agent.horaryDateFromLink('sotis-online.ru/?chr=dt:20261202223314&opt=scr:Horary2').date, '2026-12-02');
  const normalized = agent.sotisUrl('http://sotis-online.ru/?chr=dt:20261202223314');
  assert.equal(normalized.protocol, 'https:');
  assert.throws(() => agent.sotisUrl('https://sotis-online.com.evil.example/?chr=dt:20261202223314'), /sotis/i);
});

test('находит клиента в базе по имени и предупреждает о похожем имени', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-clients-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const dir = path.join(vault, 'Clients', 'alesya-zayats', 'Transits');
  await mkdir(dir, { recursive: true });
  await writeFile(path.join(dir, '2026-12-04-Транзиты.md'), '---\ntype: transits\nclient: "Алеся Заяц"\n---\n');
  assert.deepEqual(await agent.listClients(vault), [{ slug: 'alesya-zayats', name: 'Алеся Заяц' }]);
  const resolved = await agent.resolveClient(vault, 'Алеся', 'Заяц');
  assert.equal(resolved.slug, 'alesya-zayats');
  assert.equal(resolved.isNew, false);
  const similar = await agent.resolveClient(vault, 'Алеся', 'Зяцц');
  assert.equal(similar.isNew, true);
  assert.deepEqual(similar.similar.map((client) => client.slug), ['alesya-zayats']);
  assert.equal((await agent.resolveClient(vault, undefined, undefined, 'alesya-zayats')).slug, 'alesya-zayats');
  await assert.rejects(agent.resolveClient(vault, undefined, undefined, 'net-takogo'), /не найден/i);
});

test('сохраняет расшифровку хорара и защищает её от перезаписи', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-decoding-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const dir = path.join(vault, 'Clients', 'ivan-ivanov', 'Horror');
  await mkdir(dir, { recursive: true });
  const fingerprint = 'a'.repeat(64);
  await writeFile(path.join(dir, '2026-12-02-2233-Хорар.md'), `---\ntype: horary\ndate: "2026-12-02"\ntime: "22:33:14"\nclient: "Иван Иванов"\nquestion: "Стоит ли соглашаться?"\nrequest_fingerprint: "${fingerprint}"\n---\n`);
  const input = {
    action: 'horary_decoding',
    client: { firstName: 'Иван', lastName: 'Иванов' },
    date: '2026-12-02',
    time: '22:33',
    body: '## 1. Прямой ответ\n\nДа.\n\n## 2. Сигнификаторы и радикальность\n\nКарта радикальна.',
  };
  const first = await agent.runHoraryDecoding(input, { vault });
  assert.equal(first.status, 'ok');
  assert.equal(first.sources.note, 'created');
  assert.equal(first.files.note, path.join(dir, '2026-12-02-2233-Расшифровка.md'));
  const note = await readFile(first.files.note, 'utf8');
  assert.match(note, /^---\ntype: horary-decoding/m);
  assert.match(note, /client: "Иван Иванов"/);
  assert.match(note, /source: "\[\[2026-12-02-2233-Хорар\]\]"/);
  assert.match(note, new RegExp(`request_fingerprint: "${fingerprint}"`));
  assert.match(note, /## 1\. Прямой ответ/);

  const second = await agent.runHoraryDecoding(input, { vault });
  assert.equal(second.status, 'existing');
  assert.equal(second.reason, 'match');

  await writeFile(first.files.note, note.replace(fingerprint, 'b'.repeat(64)));
  const conflict = await agent.runHoraryDecoding(input, { vault });
  assert.equal(conflict.status, 'confirmation_required');
  assert.equal(conflict.reason, 'conflict');

  const replaced = await agent.runHoraryDecoding({ ...input, cacheAction: 'replace' }, { vault });
  assert.equal(replaced.status, 'ok');
  assert.equal(replaced.sources.note, 'replaced');
  assert.ok(replaced.backup);
  assert.match(await readFile(path.join(replaced.backup, '2026-12-02-2233-Расшифровка.md'), 'utf8'), /b{64}/);
});

test('хорар переиспользует папку существующего клиента после подтверждения', async (t) => {
  const vault = await mkdtemp(path.join(os.tmpdir(), 'astro-clients-'));
  t.after(() => rm(vault, { recursive: true, force: true }));
  const dir = path.join(vault, 'Clients', 'alesya-zayats', 'Transits');
  await mkdir(dir, { recursive: true });
  await writeFile(path.join(dir, '2026-12-04-Транзиты.md'), '---\ntype: transits\nclient: "Алеся Заяц"\n---\n');
  const link = 'https://sotis-online.ru/?chr=dt:20261202223314;sx:w;cid:1&opt=scr:Horary2';
  let calls = 0;
  const fetchImpl = async () => { calls += 1; return new Response(sotisHoraryFixture(), { status: 200 }); };
  const input = { action: 'horary', client: { firstName: 'Алеся', lastName: 'Зяцц' }, link };
  const pending = await agent.runHorary(input, { vault, fetchImpl });
  assert.equal(pending.status, 'confirmation_required');
  assert.equal(pending.reason, 'new_client');
  assert.deepEqual(pending.candidates, [{ slug: 'alesya-zayats', name: 'Алеся Заяц' }]);
  assert.equal(calls, 0);
  const result = await agent.runHorary({ ...input, client: { ...input.client, slug: 'alesya-zayats' } }, { vault, fetchImpl });
  assert.equal(result.status, 'ok');
  assert.equal(calls, 1);
  assert.equal(result.files.client, path.join(vault, 'Clients', 'alesya-zayats'));
  assert.match(await readFile(result.files.note, 'utf8'), /client: "Алеся Заяц"/);
  const created = await agent.runHorary({ ...input, confirmNewClient: true }, { vault, fetchImpl });
  assert.equal(created.files.client, path.join(vault, 'Clients', 'alesya-zyatsts'));
});
