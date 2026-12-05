import path from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { access, copyFile, mkdir, mkdtemp, readFile, readdir, rename, rm, writeFile } from 'node:fs/promises';
import LZString from 'lz-string';
import { julian, moonposition, nutation, planetposition, sidereal, solar } from 'astronomia';
import vsop87Bearth from 'astronomia/data/vsop87Bearth';
import vsop87Bmercury from 'astronomia/data/vsop87Bmercury';
import vsop87Bvenus from 'astronomia/data/vsop87Bvenus';
import vsop87Bmars from 'astronomia/data/vsop87Bmars';
import vsop87Bjupiter from 'astronomia/data/vsop87Bjupiter';
import vsop87Bsaturn from 'astronomia/data/vsop87Bsaturn';
import vsop87Buranus from 'astronomia/data/vsop87Buranus';
import vsop87Bneptune from 'astronomia/data/vsop87Bneptune';

const CYRILLIC = {
  а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ё: 'yo', ж: 'zh',
  з: 'z', и: 'i', й: 'y', к: 'k', л: 'l', м: 'm', н: 'n', о: 'o',
  п: 'p', р: 'r', с: 's', т: 't', у: 'u', ф: 'f', х: 'kh', ц: 'ts',
  ч: 'ch', ш: 'sh', щ: 'shch', ъ: '', ы: 'y', ь: '', э: 'e', ю: 'yu', я: 'ya',
  і: 'i', ї: 'yi', є: 'ye', ґ: 'g', ў: 'u',
};

export function clientSlug(firstName, lastName) {
  return [firstName, lastName].map((name) => {
    if (typeof name !== 'string' || !name.trim()) {
      throw new Error('Укажите имя и фамилию клиента.');
    }
    const slug = [...name.toLowerCase()].map((char) => CYRILLIC[char] ?? char).join('')
      .normalize('NFKD').replace(/\p{Mark}/gu, '')
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    if (!slug) throw new Error('Не удалось получить имя папки из имени клиента.');
    return slug;
  }).join('-');
}

function normalizeClientName(value) {
  return String(value ?? '')
    .toLowerCase()
    .replace(/ё/g, 'е')
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim();
}

function levenshteinDistance(a, b) {
  if (a === b) return 0;
  if (!a.length) return b.length;
  if (!b.length) return a.length;
  let previous = Array.from({ length: b.length + 1 }, (_, index) => index);
  for (let i = 1; i <= a.length; i += 1) {
    const current = [i];
    for (let j = 1; j <= b.length; j += 1) {
      current[j] = Math.min(
        previous[j] + 1,
        current[j - 1] + 1,
        previous[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1),
      );
    }
    previous = current;
  }
  return previous[b.length];
}

async function readClientName(directory) {
  let entries;
  try {
    entries = await readdir(directory, { withFileTypes: true });
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
  for (const entry of entries) {
    if (entry.name.startsWith('.') || entry.name === 'raw') continue;
    const full = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      const found = await readClientName(full);
      if (found) return found;
      continue;
    }
    if (!entry.name.endsWith('.md')) continue;
    const head = (await readFile(full, 'utf8')).slice(0, 4000);
    const match = head.match(/^client:\s*"?([^"\r\n]+)"?\s*$/m);
    if (match) return match[1].trim();
  }
  return null;
}

export async function listClients(vault) {
  const root = path.join(vault, 'Clients');
  let entries;
  try {
    entries = await readdir(root, { withFileTypes: true });
  } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
  const clients = [];
  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    clients.push({ slug: entry.name, name: await readClientName(path.join(root, entry.name)) });
  }
  return clients.sort((a, b) => (a.name ?? a.slug).localeCompare(b.name ?? b.slug, 'ru'));
}

function similarClients(clients, firstName, lastName) {
  const normalizedFirst = normalizeClientName(firstName);
  const normalizedLast = normalizeClientName(lastName);
  if (!normalizedFirst || !normalizedLast) return [];
  return clients.filter((client) => {
    if (!client.name) return false;
    const [first, ...rest] = normalizeClientName(client.name).split(' ');
    if (first !== normalizedFirst || !rest.length) return false;
    const last = rest[rest.length - 1];
    return last === normalizedLast
      || (last[0] === normalizedLast[0] && levenshteinDistance(last, normalizedLast) <= 2);
  });
}

export async function resolveClient(vault, firstName, lastName, requestedSlug) {
  const clients = await listClients(vault);
  if (requestedSlug !== undefined && requestedSlug !== null && requestedSlug !== '') {
    if (typeof requestedSlug !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(requestedSlug)) {
      throw new Error('Некорректное имя папки клиента.');
    }
    const existing = clients.find((client) => client.slug === requestedSlug);
    if (!existing) throw new Error('Клиент с указанным именем папки не найден в базе.');
    return { ...existing, isNew: false, similar: [] };
  }
  const name = `${firstName ?? ''} ${lastName ?? ''}`.replace(/\s+/g, ' ').trim();
  const slug = clientSlug(firstName, lastName);
  const bySlug = clients.find((client) => client.slug === slug);
  if (bySlug) return { slug, name: bySlug.name ?? name, isNew: false, similar: [] };
  const normalized = normalizeClientName(name);
  const byName = clients.filter((client) => client.name && normalizeClientName(client.name) === normalized);
  if (byName.length === 1) return { ...byName[0], isNew: false, similar: [] };
  if (byName.length > 1) {
    throw new Error('В базе несколько клиентов с таким именем. Уточните, кого выбрать.');
  }
  return { slug, name, isNew: true, similar: similarClients(clients, firstName, lastName) };
}

function isISODate(date) {
  if (typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return false;
  const parsed = new Date(`${date}T00:00:00.000Z`);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === date;
}

export function transitPaths(vault, slug, date) {
  if (typeof slug !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)) {
    throw new Error('Некорректное имя папки клиента.');
  }
  if (!isISODate(date)) {
    throw new Error('Некорректная дата транзита.');
  }
  const client = path.join(vault, 'Clients', slug);
  const prefix = path.join(client, 'raw', `transits-${date}`);
  return {
    client,
    snapshot: `${prefix}.json`,
    intervals: `${prefix}-intervals.json`,
    interpretations: `${prefix}-interpretations.json`,
    note: path.join(client, 'Transits', `${date}-Транзиты.md`),
  };
}

export function requestFromLink(link) {
  let url;
  try {
    url = new URL(link);
  } catch {
    throw new Error('Некорректная ссылка Astrodoc.');
  }
  if (url.protocol !== 'https:' || url.hostname !== 'astrodoc.pro' ||
      url.pathname !== '/transity-raschet/decoding' || url.port || url.username || url.password) {
    throw new Error('Нужна ссылка на расшифровку транзитов Astrodoc.');
  }
  const encoded = url.searchParams.get('r');
  if (!encoded) throw new Error('В ссылке отсутствуют исходные данные расчёта.');
  let decoded;
  try {
    const decompressed = LZString.decompressFromEncodedURIComponent(encoded);
    decoded = JSON.parse(decompressed || encoded);
  } catch {
    try {
      decoded = JSON.parse(encoded);
    } catch {
      throw new Error('Не удалось прочитать исходные данные из ссылки.');
    }
  }
  const request = decoded?.request ?? decoded;
  if (!request || typeof request !== 'object' || !request.natal || !request.transit) {
    throw new Error('В ссылке нет данных рождения и транзита.');
  }
  return request;
}

export function intervalRequest(snapshot) {
  function build(source, includeName) {
    const localTime = new Date(new Date(source.datetime).getTime() + source.timezone * 3600000).toISOString();
    const result = {
      date: localTime.slice(0, 10), time: localTime.slice(11, 19).replace(/:00$/, ''), place: source.place,
      ...(includeName ? { name: source.name ?? '' } : {}),
      timezone: source.timezone, latitude: source.latitude, longitude: source.longitude, hsys: source.hsys,
    };
    return result;
  }
  return {
    natal: build(snapshot.data.natal.sourceData, true),
    transit: build(snapshot.data.transit.sourceData, false),
  };
}

export function dictionaryRequest(snapshot) {
  const signs = ['Aries', 'Taurus', 'Gemini', 'Cancer', 'Leo', 'Virgo', 'Libra', 'Scorpio', 'Sagittarius', 'Capricorn', 'Aquarius', 'Pisces'];
  const cusps = snapshot.data.natal.result.houses.houses;
  const positions = snapshot.data.transit.result.snapshot;
  if (!Array.isArray(cusps) || cusps.length !== 12 || !cusps.every(Number.isFinite)) {
    throw new Error('Ответ Astrodoc не содержит корректных домов натальной карты.');
  }
  const items = [];
  for (const planet of positions.transitingPlanets) {
    if (!Number.isFinite(planet.longitude) || planet.longitude < 0 || planet.longitude >= 360) {
      throw new Error('Ответ Astrodoc содержит некорректную долготу планеты.');
    }
    items.push({ category: 'planet-in-sign', planet: planet.name, sign: signs[Math.floor(planet.longitude / 30)] });
    const house = cusps.findIndex((start, index) => {
      const end = cusps[(index + 1) % 12];
      return start < end ? planet.longitude >= start && planet.longitude < end : planet.longitude >= start || planet.longitude < end;
    });
    if (house < 0) throw new Error('Не удалось определить дом планеты по ответу Astrodoc.');
    items.push({ category: 'planet-in-house', planet: planet.name, house: house + 1 });
  }
  for (const aspect of positions.crossPlanetAspects) {
    items.push({ category: 'planet-aspect', planetA: aspect.planetA, aspect: aspect.aspectType, planetB: aspect.planetB });
  }
  for (const aspect of positions.crossPlanetToCuspAspects) {
    items.push({ category: 'house-aspect', planet: aspect.planet, aspect: aspect.aspectType, house: aspect.cusp });
  }
  const unique = [...new Set(items.map((item) => JSON.stringify(item)))].map((item) => JSON.parse(item));
  return { chart: 'transit', items: unique };
}

export function requestFingerprint(value) {
  function canonical(input) {
    if (Array.isArray(input)) return input.map(canonical);
    if (input && typeof input === 'object') {
      return Object.fromEntries(Object.keys(input).sort().map((key) => [key, canonical(input[key])]));
    }
    return input;
  }
  return createHash('sha256').update(JSON.stringify(canonical(value))).digest('hex');
}

export function renderTransitNote({ client, date, fingerprint, snapshot, intervals, interpretations }) {
  const names = {
    Sun: 'Солнце', Moon: 'Луна', Mercury: 'Меркурий', Venus: 'Венера', Mars: 'Марс',
    Jupiter: 'Юпитер', Saturn: 'Сатурн', Uranus: 'Уран', Neptune: 'Нептун', Pluto: 'Плутон',
    Proserpina: 'Прозерпина', Chiron: 'Хирон', Rahu: 'Раху', Ketu: 'Кету',
    Lilith: 'Лилит', Selena: 'Селена', Fortuna: 'Парс Фортуны',
    Aries: 'Овен', Taurus: 'Телец', Gemini: 'Близнецы', Cancer: 'Рак', Leo: 'Лев', Virgo: 'Дева',
    Libra: 'Весы', Scorpio: 'Скорпион', Sagittarius: 'Стрелец', Capricorn: 'Козерог', Aquarius: 'Водолей', Pisces: 'Рыбы',
    Conjunction: 'соединение', Opposition: 'оппозиция', Square: 'квадрат', Trine: 'тригон', Sextile: 'секстиль', Quincunx: 'квиконс',
  };
  const escapeText = (value) => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/([\\`*_[\]#])/g, '\\$1').replace(/\s+/g, ' ').trim();
  const label = (value) => escapeText(names[value] ?? value ?? '—');
  const point = (title, source) => {
    const local = new Date(new Date(source.datetime).getTime() + source.timezone * 3600000).toISOString().slice(0, 19).replace(/:00$/, '').replace('T', ' ');
    const utc = source.timezone >= 0 ? `+${source.timezone}` : String(source.timezone);
    return `- **${title}:** ${escapeText(local)} (UTC${utc}); ${escapeText(source.place || 'место не указано')}; координаты ${escapeText(source.latitude)}, ${escapeText(source.longitude)}; дома: ${escapeText(source.hsys)}\n`;
  };
  const transit = snapshot.data.transit.result.snapshot;
  const signs = ['Aries', 'Taurus', 'Gemini', 'Cancer', 'Leo', 'Virgo', 'Libra', 'Scorpio', 'Sagittarius', 'Capricorn', 'Aquarius', 'Pisces'];
  const planets = transit.transitingPlanets.map((planet) =>
    `- **${label(planet.name)}** — ${label(signs[Math.floor(planet.longitude / 30)])}, ${(planet.longitude % 30).toFixed(2)}° (долгота ${planet.longitude.toFixed(2)}°)${planet.isRetrograde ? ', ретроградная' : ''}\n`).join('');
  const aspectRows = [
    ...transit.crossPlanetAspects.map((a) => `- ${label(a.planetA)} — ${label(a.aspectType)} — ${label(a.planetB)}; орбис ${escapeText(a.orb)}°\n`),
    ...transit.crossPlanetToCuspAspects.map((a) => `- ${label(a.planet)} — ${label(a.aspectType)} — куспид дома ${escapeText(a.cusp)}; орбис ${escapeText(a.orb)}°\n`),
  ].join('');
  const periodValue = (value) => value && typeof value === 'object' ? JSON.stringify(value) : value ?? '—';
  const periods = intervals.data.cycles.map((cycle) => {
    const target = cycle.planetB ? label(cycle.planetB) : `дом ${escapeText(cycle.cusp)}`;
    const passes = cycle.passes.map((pass) => `  - Вход: ${escapeText(periodValue(pass.enterOrb))}; точность: ${escapeText(periodValue(pass.exact))}; выход: ${escapeText(periodValue(pass.leaveOrb))}\n`).join('');
    return `- **${label(cycle.planetA ?? cycle.planet)} — ${label(cycle.aspectType)} — ${target}**\n${passes}`;
  }).join('');
  const texts = interpretations.data.items.map((item) => {
    const subject = [item.planet ?? item.planetA, item.aspect, item.planetB, item.sign, item.house != null ? `дом ${item.house}` : null]
      .filter((value) => value != null).map(label).join(' — ');
    const paragraphs = typeof item.text === 'string' && item.text.trim()
      ? item.text.split(/\n\s*\n/).map((part) => escapeText(part)).filter(Boolean).join('\n\n')
      : 'Текст интерпретации не предоставлен.';
    return `### ${subject || escapeText(item.category)}\n\n${paragraphs}\n\n`;
  }).join('');
  const files = `- [Расчёт](../raw/transits-${date}.json)\n- [Периоды](../raw/transits-${date}-intervals.json)\n- [Интерпретации](../raw/transits-${date}-interpretations.json)\n`;
  return `---\ntype: transits\ndate: ${JSON.stringify(date)}\nclient: ${JSON.stringify(client)}\nrequest_fingerprint: ${JSON.stringify(fingerprint)}\n---\n\n# Транзиты на ${escapeText(date)}\n\n## Исходные данные\n\n${point('Рождение', snapshot.data.natal.sourceData)}${point('Транзит', snapshot.data.transit.sourceData)}\n## Положения планет\n\n${planets || 'Нет данных.\n'}\n## Аспекты\n\n${aspectRows || 'Нет данных.\n'}\n## Периоды\n\n${periods || 'Нет данных.\n'}\n## Интерпретации\n\n${texts || 'Нет данных.\n'}\n## Исходные ответы\n\n${files}`;
}

export async function checkCache(files, fingerprint) {
  const exists = await Promise.all([files.snapshot, files.intervals, files.interpretations].map(async (file) => {
    try {
      await access(file);
      return true;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return false;
    }
  }));
  if (!exists.some(Boolean)) {
    try {
      await access(files.note);
      return 'note_exists';
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return 'missing';
    }
  }
  let note;
  try {
    note = await readFile(files.note, 'utf8');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return 'unknown';
  }
  const frontmatter = note.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
  const saved = frontmatter?.match(/^request_fingerprint:\s*"?([a-f0-9]{64})"?\s*$/m)?.[1];
  if (!saved) return 'unknown';
  return saved === fingerprint ? 'match' : 'conflict';
}

export function utcOffsets(timeZone, date, time) {
  if (typeof timeZone !== 'string' || !timeZone.trim()) throw new Error('Укажите часовой пояс.');
  if (!isISODate(date) || typeof time !== 'string' || !/^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(time)) {
    throw new Error('Для определения часового пояса нужны корректные дата и время.');
  }
  let formatter;
  try {
    formatter = new Intl.DateTimeFormat('en-US', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    });
  } catch {
    throw new Error('Неизвестный часовой пояс.');
  }
  const localAsUTC = (parts) => {
    const value = new Date(0);
    value.setUTCFullYear(Number(parts.year), Number(parts.month) - 1, Number(parts.day));
    value.setUTCHours(Number(parts.hour), Number(parts.minute), Number(parts.second), 0);
    return value.getTime();
  };
  const localTime = (instant) => localAsUTC(Object.fromEntries(formatter.formatToParts(instant).map((part) => [part.type, part.value])));
  const [year, month, day] = date.split('-');
  const [hour, minute, second = '00'] = time.split(':');
  const target = localAsUTC({ year, month, day, hour, minute, second });
  const offsets = new Set();
  for (let hours = -48; hours <= 48; hours += 6) {
    const instant = target + hours * 3600000;
    offsets.add(localTime(instant) - instant);
  }
  return [...offsets].filter((offset) => localTime(target - offset) === target)
    .map((offset) => offset / 3600000).sort((a, b) => a - b);
}

export async function searchLocalities(name, fetchImpl = fetch) {
  if (typeof name !== 'string' || name.trim().length < 3 || name.length > 150) {
    throw new Error('Для поиска места укажите не менее трёх символов.');
  }
  const url = new URL('https://astrodoc.pro/api/locality/search');
  url.searchParams.set('name', name.trim());
  url.searchParams.set('limit', '10');
  const response = await fetchImpl(url, { redirect: 'error', signal: AbortSignal.timeout(30000) });
  if (!response.ok) throw new Error(`Поиск места Astrodoc вернул HTTP ${response.status}.`);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error('Поиск места Astrodoc вернул некорректный JSON.');
  }
  if (data?.success !== true || !Array.isArray(data.data)) throw new Error('Поиск места Astrodoc не вернул список результатов.');
  const coordinate = (value) => value === null || value === undefined || value === '' || !Number.isFinite(Number(value)) ? null : Number(value);
  return data.data.map((place) => ({
    id: place.geonameid,
    name: place.asciiname_ru || place.asciiname,
    country: place.country_data?.name_ru || place.country_data?.name || place.country || '',
    region: place.admin1_data?.asciiname_ru || place.admin1_data?.asciiname || '',
    latitude: coordinate(place.latitude), longitude: coordinate(place.longitude),
    timeZone: place.time_zone || null,
  }));
}

export async function postAstro(endpoint, body, fetchImpl = fetch) {
  const routes = {
    snapshot: '/api/astro/transit/snapshot',
    intervals: '/api/astro/transit/intervals',
    interpretations: '/api/astro/dictionary/bulk',
  };
  if (!Object.hasOwn(routes, endpoint)) throw new Error('Неизвестный запрос Astrodoc.');
  const response = await fetchImpl(`https://astrodoc.pro${routes[endpoint]}`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
    redirect: 'error', signal: AbortSignal.timeout(90000),
  });
  if (!response.ok) throw new Error(`Astrodoc вернул HTTP ${response.status} для ${endpoint}.`);
  const raw = await response.text();
  let result;
  try {
    result = JSON.parse(raw);
  } catch {
    throw new Error(`Astrodoc вернул некорректный JSON для ${endpoint}.`);
  }
  if (result?.success !== true || result.data === undefined || result.data === null) {
    throw new Error(`Astrodoc не подтвердил успешный результат для ${endpoint}.`);
  }
  return raw;
}

function validateRequest(request) {
  for (const [key, label] of [['natal', 'рождения'], ['transit', 'транзита']]) {
    const point = request?.[key];
    if (!point || typeof point !== 'object' || Array.isArray(point)) throw new Error(`Укажите данные ${label}.`);
    if (!isISODate(point.date)) throw new Error(`Укажите корректную дату ${label} в формате YYYY-MM-DD.`);
    if (typeof point.time !== 'string' || !/^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(point.time)) {
      throw new Error(`Укажите корректное время ${label} в формате HH:mm.`);
    }
    if (!Number.isFinite(point.latitude) || point.latitude < -90 || point.latitude > 90) throw new Error(`Укажите широту места ${label}.`);
    if (!Number.isFinite(point.longitude) || point.longitude < -180 || point.longitude > 180) throw new Error(`Укажите долготу места ${label}.`);
    if (!Number.isFinite(point.timezone) || point.timezone < -14 || point.timezone > 14) throw new Error(`Укажите смещение UTC для ${label}.`);
    if (typeof point.hsys !== 'string' || !point.hsys.trim()) throw new Error(`Укажите систему домов для ${label}.`);
  }
}

export async function runTransit(input, { vault, post }) {
  const request = input.link ? requestFromLink(input.link) : input.request;
  validateRequest(request);
  const client = await resolveClient(vault, input.client?.firstName, input.client?.lastName, input.client?.slug);
  if (client.isNew && client.similar.length && input.confirmNewClient !== true) {
    return {
      status: 'confirmation_required',
      reason: 'new_client',
      client: client.name,
      candidates: client.similar.map(({ slug, name }) => ({ slug, name })),
    };
  }
  const files = transitPaths(vault, client.slug, request.transit.date);
  const fingerprint = requestFingerprint(request);
  const cache = await checkCache(files, fingerprint);
  let resume = false;
  if (cache === 'unknown' && input.cacheAction === 'resume') {
    try {
      await access(files.note);
      return { status: 'confirmation_required', reason: 'note_exists', files };
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      resume = true;
    }
  }
  const conflict = (cache === 'conflict' || cache === 'unknown' || cache === 'note_exists') && !resume;
  if (conflict && input.cacheAction === 'use_existing') return { status: 'existing', reason: cache, files };
  if (conflict && input.cacheAction !== 'replace') return { status: 'confirmation_required', reason: cache, files };

  await mkdir(path.dirname(files.snapshot), { recursive: true, mode: 0o700 });
  await mkdir(path.dirname(files.note), { recursive: true, mode: 0o700 });
  const stage = conflict ? await mkdtemp(path.join(files.client, '.staging-')) : null;
  const working = stage ? Object.fromEntries(['snapshot', 'intervals', 'interpretations', 'note'].map((key) => [key, path.join(stage, path.basename(files[key]))])) : files;
  try {
    const snapshot = await getOrFetchRaw(working.snapshot, () => post('snapshot', request));
    const intervals = await getOrFetchRaw(working.intervals, () => post('intervals', intervalRequest(snapshot.value)));
    const interpretations = await getOrFetchRaw(working.interpretations, () => post('interpretations', dictionaryRequest(snapshot.value)));
    const note = renderTransitNote({
      client: client.name,
      date: request.transit.date, fingerprint,
      snapshot: snapshot.value, intervals: intervals.value, interpretations: interpretations.value,
    });
    let noteSource = 'created';
    try {
      await writeFile(working.note, note, { flag: 'wx', mode: 0o600 });
    } catch (error) {
      if (error.code !== 'EEXIST') throw error;
      noteSource = 'existing';
    }
    let backup;
    if (stage) {
      const history = path.join(files.client, '.history');
      await mkdir(history, { recursive: true, mode: 0o700 });
      backup = await mkdtemp(path.join(history, `${request.transit.date}-`));
      for (const key of ['snapshot', 'intervals', 'interpretations', 'note']) {
        try {
          await copyFile(files[key], path.join(backup, path.basename(files[key])));
        } catch (error) {
          if (error.code !== 'ENOENT') throw error;
        }
      }
      for (const key of ['snapshot', 'intervals', 'interpretations', 'note']) await rename(working[key], files[key]);
      noteSource = 'replaced';
    }
    return {
      status: 'ok', files, ...(backup ? { backup } : {}),
      sources: { snapshot: snapshot.source, intervals: intervals.source, interpretations: interpretations.source, note: noteSource },
    };
  } finally {
    if (stage) await rm(stage, { recursive: true, force: true });
  }
}

export async function getOrFetchRaw(file, fetchRaw) {
  let cached;
  try {
    cached = await readFile(file, 'utf8');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  if (cached !== undefined) return { source: 'cache', value: JSON.parse(cached) };

  const raw = await fetchRaw();
  const value = JSON.parse(raw);
  await mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  try {
    await writeFile(file, raw, { flag: 'wx', mode: 0o600 });
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    return { source: 'cache', value: JSON.parse(await readFile(file, 'utf8')) };
  }
  return { source: 'api', value };
}

const HORARY_SIGNS = ['Овен', 'Телец', 'Близнецы', 'Рак', 'Лев', 'Дева', 'Весы', 'Скорпион', 'Стрелец', 'Козерог', 'Водолей', 'Рыбы'];
const HORARY_PLANETS = {
  0: 'Солнце', 1: 'Луна', 2: 'Меркурий', 3: 'Венера', 4: 'Марс', 5: 'Юпитер',
  6: 'Сатурн', 7: 'Уран', 8: 'Нептун', 9: 'Плутон', 11: 'Раху', 12: 'Лилит',
  15: 'Хирон', 33: 'Кету', 34: 'Кету', 56: 'Селена', 57: 'Прозерпина',
};
const HORARY_PLANET_ORDER = ['Солнце', 'Луна', 'Меркурий', 'Венера', 'Марс', 'Юпитер', 'Сатурн', 'Уран', 'Нептун', 'Плутон', 'Хирон', 'Раху', 'Кету', 'Лилит', 'Селена', 'Прозерпина'];
const HORARY_ASPECT_ORDER = ['Соединение', 'Оппозиция', 'Квадрат', 'Тригон', 'Секстиль', 'Квиконс'];

function decodeHtmlEntities(value) {
  const fromCodePoint = (code) => (Number.isInteger(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : '');
  return String(value)
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => fromCodePoint(parseInt(hex, 16)))
    .replace(/&#(\d+);/g, (_, dec) => fromCodePoint(Number(dec)))
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'").replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&')
    .replace(/&deg;/g, '°').replace(/&prime;/g, '′').replace(/&Prime;/g, '″');
}

function roundNumber(value, digits = 2) {
  return Number(Number(value).toFixed(digits));
}

function isHoraryTime(value) {
  return typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(value);
}

function parseHoraryDms(text) {
  const match = String(text).match(/(\d+)([NSEW])(\d+)(?:[′'](\d+))?/);
  if (!match) return null;
  const value = Number(match[1]) + Number(match[3]) / 60 + Number(match[4] || 0) / 3600;
  return /[SW]/.test(match[2]) ? -value : value;
}

function parseHoraryTimezone(text) {
  const value = String(text);
  const match = value.match(/GMT\s*([+-])(\d{1,2})(?::(\d{2}))?/)
    ?? value.match(/\(\s*([+-])(\d{1,2}):(\d{2})\s*\)/);
  if (!match) return null;
  const hours = Number(match[2]) + Number(match[3] || 0) / 60;
  return match[1] === '-' ? -hours : hours;
}

function formatHoraryTimezone(offset) {
  const total = Math.round(Math.abs(offset) * 60);
  const hours = String(Math.floor(total / 60)).padStart(2, '0');
  const minutes = String(total % 60).padStart(2, '0');
  return `UTC${offset < 0 ? '-' : '+'}${hours}:${minutes}`;
}

function horaryHouseOf(longitude, houses) {
  for (let index = 0; index < houses.length; index += 1) {
    const start = houses[index].longitude;
    const end = houses[(index + 1) % houses.length].longitude;
    if (start < end ? longitude >= start && longitude < end : longitude >= start || longitude < end) {
      return houses[index].house;
    }
  }
  return null;
}

const DEGREES = Math.PI / 180;
const RADIANS = 180 / Math.PI;
const HORARY_MAJOR_ANGLES = new Set([0, 60, 90, 120, 180]);
const HORARY_CLASSICAL_PLANETS = new Set(['Солнце', 'Луна', 'Меркурий', 'Венера', 'Марс', 'Юпитер', 'Сатурн']);
const HORARY_SIGN_EXEMPT_VOC = new Set(['Телец', 'Рак', 'Стрелец', 'Рыбы']);
const HORARY_EARTH = new planetposition.Planet(vsop87Bearth);
const HORARY_EPHEMERIDES = {
  Меркурий: new planetposition.Planet(vsop87Bmercury),
  Венера: new planetposition.Planet(vsop87Bvenus),
  Марс: new planetposition.Planet(vsop87Bmars),
  Юпитер: new planetposition.Planet(vsop87Bjupiter),
  Сатурн: new planetposition.Planet(vsop87Bsaturn),
  Уран: new planetposition.Planet(vsop87Buranus),
  Нептун: new planetposition.Planet(vsop87Bneptune),
};
const HORARY_SPEED_PLANETS = ['Солнце', 'Луна', ...Object.keys(HORARY_EPHEMERIDES)];

function normalizeDegrees(value) {
  return ((value % 360) + 360) % 360;
}

function horaryMoment(chart) {
  if (!isISODate(chart?.date) || !isHoraryTime(chart?.time)) {
    throw new Error('Для астрономического расчёта нужны дата и время хорара.');
  }
  if (!Number.isFinite(chart?.timezone)) throw new Error('Для астрономического расчёта нужен часовой пояс хорара.');
  const [year, month, day] = chart.date.split('-').map(Number);
  const [hours, minutes, seconds = 0] = chart.time.split(':').map(Number);
  // Date.UTC ожидает месяц с нуля; часовой пояс переводит местное время в UTC.
  const utc = new Date(Date.UTC(year, month - 1, day, hours, minutes, seconds) - chart.timezone * 3600000);
  return { date: utc, jd: julian.DateToJD(utc), jde: julian.DateToJDE(utc) };
}

export function horaryJde(chart) {
  return horaryMoment(chart).jde;
}

const horaryEarthCache = new Map();

function horaryEarth(jde) {
  const key = jde.toFixed(9);
  const cached = horaryEarthCache.get(key);
  if (cached) return cached;
  const position = HORARY_EARTH.position(jde);
  horaryEarthCache.set(key, position);
  return position;
}

function geocentricLongitude(name, jde) {
  if (name === 'Луна') return normalizeDegrees(moonposition.position(jde).lon * RADIANS);
  if (name === 'Солнце') return normalizeDegrees(solar.apparentVSOP87(HORARY_EARTH, jde).lon * RADIANS);
  const ephemeris = HORARY_EPHEMERIDES[name];
  if (!ephemeris) return null;
  const planet = ephemeris.position(jde);
  const earth = horaryEarth(jde);
  // Прямоугольные эклиптические координаты: разность гелиоцентрических векторов.
  const x = planet.range * Math.cos(planet.lat) * Math.cos(planet.lon)
    - earth.range * Math.cos(earth.lat) * Math.cos(earth.lon);
  const y = planet.range * Math.cos(planet.lat) * Math.sin(planet.lon)
    - earth.range * Math.cos(earth.lat) * Math.sin(earth.lon);
  return normalizeDegrees(Math.atan2(y, x) * RADIANS);
}

function dailySpeed(name, jde) {
  const start = geocentricLongitude(name, jde);
  const end = geocentricLongitude(name, jde + 1);
  if (start === null || end === null) return null;
  // Разница за сутки; диапазон приводим к [-180, 180), чтобы не поймать переход через 0°.
  return roundNumber(((end - start + 540) % 360) - 180, 4);
}

export function computePlanetSpeeds(chart) {
  const jde = horaryJde(chart);
  const speeds = {};
  for (const name of HORARY_SPEED_PLANETS) {
    const speed = dailySpeed(name, jde);
    if (speed === null) continue;
    speeds[name] = {
      speed,
      motion: Math.abs(speed) < 0.005 ? 'stationary' : (speed > 0 ? 'direct' : 'retrograde'),
    };
  }
  return speeds;
}

function regiomontanusAsc2(x, latitude, sine, cose) {
  let ass = -Math.tan(latitude * DEGREES) * sine + cose * Math.cos(x * DEGREES);
  let sinx = Math.sin(x * DEGREES);
  if (Math.abs(ass) < 1e-12) ass = 0;
  if (Math.abs(sinx) < 1e-12) sinx = 0;
  if (sinx === 0) {
    ass = ass < 0 ? -1e-12 : 1e-12;
  } else if (ass === 0) {
    ass = sinx < 0 ? -90 : 90;
  } else {
    ass = Math.atan(sinx / ass) * RADIANS;
  }
  if (ass < 0) ass += 180;
  return ass;
}

function regiomontanusAsc1(x, latitude, sine, cose) {
  const angle = normalizeDegrees(x);
  const quadrant = Math.floor(angle / 90) + 1;
  if (Math.abs(90 - latitude) < 1e-12) return 180;
  if (Math.abs(90 + latitude) < 1e-12) return 0;
  let result;
  if (quadrant === 1) result = regiomontanusAsc2(angle, latitude, sine, cose);
  else if (quadrant === 2) result = 180 - regiomontanusAsc2(180 - angle, -latitude, sine, cose);
  else if (quadrant === 3) result = 180 + regiomontanusAsc2(angle - 180, -latitude, sine, cose);
  else result = 360 - regiomontanusAsc2(360 - angle, latitude, sine, cose);
  return normalizeDegrees(result);
}

export function computeRegiomontanusHouses(chart) {
  if (!Number.isFinite(chart?.latitude) || !Number.isFinite(chart?.longitude)) return null;
  const moment = horaryMoment(chart);
  // Звёздное время и наклон эклиптики берём из astronomia, дома считаем по формулам Региомонтануса.
  const siderealDegrees = sidereal.apparent(moment.jd) * 15 / 3600;
  const armc = normalizeDegrees(siderealDegrees + chart.longitude);
  const obliquity = (nutation.meanObliquity(moment.jde) + nutation.nutation(moment.jde)[1]) * RADIANS;
  const sine = Math.sin(obliquity * DEGREES);
  const cose = Math.cos(obliquity * DEGREES);
  const theta = armc * DEGREES;
  const mc = normalizeDegrees(Math.atan2(Math.sin(theta), Math.cos(theta) * cose) * RADIANS);
  const latitude = chart.latitude;
  const poleOne = Math.atan(Math.tan(latitude * DEGREES) * 0.5) * RADIANS;
  const poleTwo = Math.atan(Math.tan(latitude * DEGREES) * Math.cos(30 * DEGREES)) * RADIANS;
  const ascendant = regiomontanusAsc1(armc + 90, latitude, sine, cose);
  const cusp11 = regiomontanusAsc1(armc + 30, poleOne, sine, cose);
  const cusp12 = regiomontanusAsc1(armc + 60, poleTwo, sine, cose);
  const cusp2 = regiomontanusAsc1(armc + 120, poleTwo, sine, cose);
  const cusp3 = regiomontanusAsc1(armc + 150, poleOne, sine, cose);
  const longitudes = [
    ascendant,
    cusp2,
    cusp3,
    normalizeDegrees(mc + 180),
    normalizeDegrees(cusp11 + 180),
    normalizeDegrees(cusp12 + 180),
    normalizeDegrees(ascendant + 180),
    normalizeDegrees(cusp2 + 180),
    normalizeDegrees(cusp3 + 180),
    mc,
    cusp11,
    cusp12,
  ];
  return {
    housesSystem: 'Региомонтан',
    ascendant: roundNumber(ascendant),
    midheaven: roundNumber(mc),
    houses: longitudes.map((longitude, index) => ({
      house: index + 1,
      longitude: roundNumber(longitude),
      sign: HORARY_SIGNS[Math.floor(longitude / 30)],
      degree: roundNumber(longitude % 30),
    })),
  };
}

export function assessMoonVoidOfCourse(chart) {
  const moon = chart?.planets?.find((planet) => planet.name === 'Луна');
  if (!moon) return null;
  const computed = chart.planets.some((planet) => Number.isFinite(planet.speed)) ? null : computePlanetSpeeds(chart);
  const speedOf = (name) => {
    const planet = chart.planets.find((item) => item.name === name);
    return planet && Number.isFinite(planet.speed) ? planet.speed : (computed?.[name]?.speed ?? 0);
  };
  const applying = (chart.aspects ?? []).filter((aspect) => {
    if (aspect.direction !== '><' || !HORARY_MAJOR_ANGLES.has(aspect.angle)) return false;
    const other = aspect.planetA === 'Луна' ? aspect.planetB : aspect.planetA;
    return (aspect.planetA === 'Луна' || aspect.planetB === 'Луна') && HORARY_CLASSICAL_PLANETS.has(other);
  });
  const moonSpeed = Number.isFinite(moon.speed) ? moon.speed : speedOf('Луна');
  const details = applying.map((aspect) => {
    const otherName = aspect.planetA === 'Луна' ? aspect.planetB : aspect.planetA;
    const relativeSpeed = Math.abs(moonSpeed - speedOf(otherName));
    const daysToExact = relativeSpeed > 1e-9 ? aspect.orb / relativeSpeed : null;
    return {
      type: aspect.type,
      angle: aspect.angle,
      planet: otherName,
      orb: aspect.orb,
      daysToExact: daysToExact === null ? null : roundNumber(daysToExact, 2),
    };
  });
  const daysToIngress = Number.isFinite(moon.daysToIngress) ? moon.daysToIngress : null;
  const beforeIngress = details.filter((item) =>
    item.daysToExact !== null && (daysToIngress === null || item.daysToExact < daysToIngress));
  const signExempt = HORARY_SIGN_EXEMPT_VOC.has(moon.sign);
  const voidOfCourse = beforeIngress.length === 0;
  return {
    voidOfCourse,
    signExempt,
    effective: voidOfCourse && !signExempt,
    sign: moon.sign,
    daysToIngress,
    applyingAspects: details,
  };
}

export function parseSotisHorary(html, sourceLink = '') {
  if (typeof html !== 'string' || !html.trim()) throw new Error('Sotis вернул пустой ответ.');
  const nil = Number(html.match(/data-nil="([-\d.]+)"/)?.[1]);
  if (!Number.isFinite(nil)) throw new Error('В ответе Sotis нет данных карты. Проверьте ссылку.');
  const ascendant = ((nil + 180) % 360 + 360) % 360;

  const infoBlock = html.match(/<div class="chart-info-one">([\s\S]*?)<\/div>\s*<svg/)?.[1] ?? '';
  const info = [...infoBlock.matchAll(/<div>([^<]*)<\/div>/g)].map((match) => match[1].trim());
  const natalRaw = decodeHtmlEntities(html.match(/data-t="(Натал:[^"]*)"/)?.[1] ?? '');
  const natal = natalRaw.match(/(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})/);
  if (!natal) throw new Error('В ответе Sotis не найдены дата и время карты.');
  const timezone = parseHoraryTimezone(natalRaw) ?? parseHoraryTimezone(info[1] ?? '') ?? 0;
  const place = natalRaw.match(/title='([^']+)'/)?.[1] ?? null;
  const nameRaw = html.match(/class="title">\s*([^<]*?)\s*<div/)?.[1] ?? '';
  const name = nameRaw && !/^NoName$/i.test(nameRaw) ? nameRaw : null;
  const latitude = parseHoraryDms(info[3] ?? '') ?? parseHoraryDms(natalRaw.match(/(\d+[NS]\d+(?:[′']\d+)?)\s*,?\s*$/)?.[1] ?? '');
  const longitude = parseHoraryDms(info[2] ?? '') ?? parseHoraryDms(natalRaw.match(/(\d+[EW]\d+(?:[′']\d+)?)/)?.[1] ?? '');

  const planets = [];
  const planetPattern = /<circle\b[^>]*\bcx="([-\d.]+)"[^>]*\bcy="([-\d.]+)"[^>]*><\/circle>\s*<g class="obj" data-t="#PLANET-0-(\d+)"[^>]*>([\s\S]*?)<\/g>/g;
  for (const match of html.matchAll(planetPattern)) {
    const planetName = HORARY_PLANETS[Number(match[3])];
    if (!planetName) continue;
    const theta = Math.atan2(400 - Number(match[2]), Number(match[1]) - 400) * 180 / Math.PI;
    const longitudeValue = ((theta + ascendant - 180) % 360 + 360) % 360;
    planets.push({
      name: planetName,
      longitude: roundNumber(longitudeValue),
      sign: HORARY_SIGNS[Math.floor(longitudeValue / 30)],
      degree: roundNumber(longitudeValue % 30),
      retrograde: />R<\/text>/.test(match[4]),
    });
  }
  if (!planets.length) throw new Error('В ответе Sotis не найдены положения планет.');

  const cuspsRaw = [];
  const cuspPattern = /<g class="obj" onClick="objClick\('HOUSE','0:(\d+)'\)"><text[^>]*>(\d+)<\/text><text[^>]*data-t="#CUSPID-0-\d+"[^>]*>([A-Z])<\/text><\/g>/g;
  for (const match of html.matchAll(cuspPattern)) {
    cuspsRaw.push({ index: Number(match[1]), degree: Number(match[2]), letter: match[3] });
  }
  if (cuspsRaw.length !== 12) throw new Error('В ответе Sotis не найдены дома карты.');
  const glyphOffset = ((Math.floor(ascendant / 30) - (cuspsRaw[0].letter.charCodeAt(0) - 65)) % 12 + 12) % 12;
  const houses = cuspsRaw.map((cusp) => {
    const signIndex = (cusp.letter.charCodeAt(0) - 65 + glyphOffset) % 12;
    const exact = cusp.index === 0 ? ascendant : (cusp.index === 6 ? (ascendant + 180) % 360 : null);
    const longitudeValue = exact ?? signIndex * 30 + cusp.degree - 0.5;
    return {
      house: cusp.index + 1,
      longitude: roundNumber(((longitudeValue % 360) + 360) % 360),
      sign: HORARY_SIGNS[Math.floor((longitudeValue % 360 + 360) % 360 / 30)],
      degree: exact === null ? cusp.degree : roundNumber(exact % 30),
    };
  });

  for (const planet of planets) planet.house = horaryHouseOf(planet.longitude, houses);

  // В разметке Sotis нет полей скорости и выбора системы домов, поэтому эти показатели
  // рассчитываем локально по astronomia; SVG-парсер остаётся источником положений и аспектов.
  const speedChart = { date: `${natal[3]}-${natal[2]}-${natal[1]}`, time: `${natal[4]}:${natal[5]}:${natal[6]}`, timezone };
  const speeds = computePlanetSpeeds(speedChart);
  for (const planet of planets) {
    const motion = speeds[planet.name];
    if (!motion) continue;
    planet.speed = motion.speed;
    planet.motion = motion.motion;
    planet.degreesToSignEnd = roundNumber(30 - planet.degree);
    planet.daysToIngress = motion.motion === 'stationary'
      ? null
      : roundNumber((motion.speed > 0 ? 30 - planet.degree : planet.degree) / Math.abs(motion.speed), 2);
  }

  const aspects = [];
  const seen = new Set();
  const aspectPattern = /data-t="((?:Соединение|Оппозиция|Квадрат|Тригон|Секстиль|Квиконс) \(\d+\) [^"]+)"/g;
  for (const match of html.matchAll(aspectPattern)) {
    const text = decodeHtmlEntities(match[1]);
    if (seen.has(text)) continue;
    seen.add(text);
    const parsed = text.match(/^(\S+)\s+\((\d+)\)\s+(.+?)\s+(<>|><)\s+(.+?)\s+\((-?\d+)°(\d+)′(?:(\d+)″)?\)$/);
    if (!parsed) continue;
    const orb = Math.abs(Number(parsed[6])) + Number(parsed[7]) / 60 + Number(parsed[8] || 0) / 3600;
    aspects.push({
      type: parsed[1],
      angle: Number(parsed[2]),
      planetA: parsed[3].trim(),
      planetB: parsed[5].trim(),
      direction: parsed[4],
      orb: roundNumber(orb),
      orbText: `${parsed[6]}°${parsed[7]}′${parsed[8] ? `${parsed[8]}″` : ''}`,
    });
  }

  return {
    source: 'sotis-online',
    sourceLink,
    name,
    date: `${natal[3]}-${natal[2]}-${natal[1]}`,
    time: `${natal[4]}:${natal[5]}:${natal[6]}`,
    timezone,
    place,
    latitude: latitude === null ? null : roundNumber(latitude, 5),
    longitude: longitude === null ? null : roundNumber(longitude, 5),
    ascendant: roundNumber(ascendant),
    housesSystem: 'Плацидус',
    houses,
    planets,
    aspects,
    regiomontanus: computeRegiomontanusHouses({
      date: `${natal[3]}-${natal[2]}-${natal[1]}`,
      time: `${natal[4]}:${natal[5]}:${natal[6]}`,
      timezone,
      latitude,
      longitude,
    }),
    moonVoidOfCourse: assessMoonVoidOfCourse({
      date: `${natal[3]}-${natal[2]}-${natal[1]}`,
      time: `${natal[4]}:${natal[5]}:${natal[6]}`,
      timezone,
      planets,
      aspects,
    }),
  };
}

export function horaryPaths(vault, slug, date, time) {
  if (typeof slug !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)) {
    throw new Error('Некорректное имя папки клиента.');
  }
  if (!isISODate(date)) throw new Error('Некорректная дата хорара.');
  if (!isHoraryTime(time)) throw new Error('Некорректное время хорара.');
  const stamp = `${date}-${time.slice(0, 5).replace(':', '')}`;
  const client = path.join(vault, 'Clients', slug);
  return {
    client,
    snapshot: path.join(client, 'raw', `horary-${stamp}.json`),
    note: path.join(client, 'Horror', `${stamp}-Хорар.md`),
  };
}

export function horaryDecodingPaths(vault, slug, date, time) {
  if (typeof slug !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)) {
    throw new Error('Некорректное имя папки клиента.');
  }
  if (!isISODate(date)) throw new Error('Некорректная дата хорара.');
  if (!isHoraryTime(time)) throw new Error('Некорректное время хорара.');
  const stamp = `${date}-${time.slice(0, 5).replace(':', '')}`;
  const client = path.join(vault, 'Clients', slug);
  return {
    client,
    source: path.join(client, 'Horror', `${stamp}-Хорар.md`),
    note: path.join(client, 'Horror', `${stamp}-Расшифровка.md`),
  };
}

export function sotisUrl(link) {
  if (typeof link !== 'string' || !link.trim()) throw new Error('Некорректная ссылка Sotis.');
  const raw = link.trim();
  const candidate = /^[a-z][a-z0-9+.-]*:/i.test(raw) ? raw : `https://${raw}`;
  let url;
  try {
    url = new URL(candidate);
  } catch {
    throw new Error('Некорректная ссылка Sotis.');
  }
  if (!['http:', 'https:'].includes(url.protocol)
    || !['sotis-online.ru', 'sotis-online.com', 'www.sotis-online.ru', 'www.sotis-online.com'].includes(url.hostname)) {
    throw new Error('Нужна ссылка на карту с сайта sotis-online.ru или sotis-online.com.');
  }
  url.protocol = 'https:';
  return url;
}

export function horaryDateFromLink(link) {
  const url = sotisUrl(link);
  const chr = url.searchParams.get('chr') ?? '';
  const params = {};
  for (const part of chr.split(';')) {
    const colon = part.indexOf(':');
    if (colon !== -1) params[part.slice(0, colon).trim()] = part.slice(colon + 1).trim();
  }
  if (/^\d{14}$/.test(params.dt ?? '')) {
    const dt = params.dt;
    return {
      date: `${dt.slice(0, 4)}-${dt.slice(4, 6)}-${dt.slice(6, 8)}`,
      time: `${dt.slice(8, 10)}:${dt.slice(10, 12)}:${dt.slice(12, 14)}`,
    };
  }
  return null;
}

function formatGmtParameter(offset) {
  const total = Math.round(Math.abs(offset) * 60);
  const hours = String(Math.floor(total / 60)).padStart(2, '0');
  const minutes = String(total % 60).padStart(2, '0');
  return `${offset < 0 ? '-' : '+'}${hours}:${minutes}`;
}

export function horaryLinkFromRequest(request) {
  if (!request || typeof request !== 'object' || Array.isArray(request)) throw new Error('Укажите данные хорара.');
  if (!isISODate(request.date)) throw new Error('Укажите корректную дату хорара в формате YYYY-MM-DD.');
  if (!isHoraryTime(request.time)) throw new Error('Укажите корректное время хорара в формате HH:mm.');
  if (!Number.isFinite(request.latitude) || request.latitude < -90 || request.latitude > 90) throw new Error('Укажите широту места хорара.');
  if (!Number.isFinite(request.longitude) || request.longitude < -180 || request.longitude > 180) throw new Error('Укажите долготу места хорара.');
  if (!Number.isFinite(request.timezone) || request.timezone < -14 || request.timezone > 14) throw new Error('Укажите смещение UTC для хорара.');
  const dt = `${request.date.replace(/-/g, '')}${request.time.replace(/:/g, '').padEnd(6, '0').slice(0, 6)}`;
  const chr = `dt:${dt};sx:w;lat:${request.latitude};lon:${request.longitude};gmt:${formatGmtParameter(request.timezone)}`;
  const url = new URL('https://sotis-online.ru/');
  url.searchParams.set('chr', chr);
  url.searchParams.set('opt', 'scr:Horary2');
  return url.href;
}

export async function fetchSotisHorary(link, fetchImpl = fetch) {
  const url = sotisUrl(link);
  const response = await fetchImpl(url, {
    redirect: 'error',
    headers: {
      'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36',
      accept: 'text/html,application/xhtml+xml',
    },
    signal: AbortSignal.timeout(30000),
  });
  if (!response.ok) throw new Error(`Sotis вернул HTTP ${response.status}.`);
  const html = await response.text();
  return parseSotisHorary(html, url.href);
}

export async function checkHoraryCache(files, fingerprint) {
  const exists = async (file) => {
    try {
      await access(file);
      return true;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return false;
    }
  };
  const [hasSnapshot, hasNote] = await Promise.all([exists(files.snapshot), exists(files.note)]);
  if (!hasSnapshot && !hasNote) return 'missing';
  if (!hasNote) return 'unknown';
  const note = await readFile(files.note, 'utf8');
  const frontmatter = note.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
  const saved = frontmatter?.match(/^request_fingerprint:\s*"?([a-f0-9]{64})"?\s*$/m)?.[1];
  if (!saved) return 'unknown';
  return saved === fingerprint ? 'match' : 'conflict';
}

function formatHoraryDegree(value) {
  return `${Number(value).toFixed(2).replace(/\.00$/, '').replace(/(\.\d)0$/, '$1')}°`;
}

export function renderHoraryNote({ client, chart, fingerprint, question = '' }) {
  const escapeText = (value) => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/([\\`*_[\]#])/g, '\\$1').replace(/\s+/g, ' ').trim();
  const place = chart.place ? escapeText(chart.place) : 'не указано';
  const coordinates = chart.latitude !== null && chart.longitude !== null
    ? `${escapeText(chart.latitude)}, ${escapeText(chart.longitude)}`
    : 'не указаны';
  const planetOrder = (name) => {
    const index = HORARY_PLANET_ORDER.indexOf(name.replace(/\s*\(.*\)$/, ''));
    return index === -1 ? 99 : index;
  };
  const planets = [...chart.planets].sort((a, b) => planetOrder(a.name) - planetOrder(b.name));
  const ascendantHouse = chart.houses?.[0];
  const planetRows = planets.map((planet) =>
    `| ${escapeText(planet.name)} | ${escapeText(planet.sign)} | ${formatHoraryDegree(planet.degree)} | ${planet.house ?? '—'} | ${planet.retrograde ? 'R' : '—'} |`).join('\n');
  const houseRows = chart.houses.map((house) =>
    `| ${house.house} | ${escapeText(house.sign)} | ${formatHoraryDegree(house.degree)} |`).join('\n');
  const aspects = [...chart.aspects].sort((a, b) => {
    const byOrb = a.orb - b.orb;
    return byOrb || HORARY_ASPECT_ORDER.indexOf(a.type) - HORARY_ASPECT_ORDER.indexOf(b.type);
  });
  const aspectRows = aspects.map((aspect) =>
    `| ${escapeText(aspect.type)} | ${escapeText(aspect.planetA)} | ${escapeText(aspect.planetB)} | ${escapeText(aspect.orbText)} | ${aspect.direction === '><' ? 'сходящийся' : 'расходящийся'} |`).join('\n');
  const speedRows = planets.filter((planet) => Number.isFinite(planet.speed)).map((planet) =>
    `| ${escapeText(planet.name)} | ${planet.speed > 0 ? '+' : ''}${planet.speed} | ${planet.motion === 'retrograde' ? 'ретро' : (planet.motion === 'stationary' ? 'стационар' : 'директ')} | ${planet.daysToIngress ?? '—'} |`).join('\n');
  const regio = chart.regiomontanus;
  const regioRows = regio?.houses?.map((house) =>
    `| ${house.house} | ${escapeText(house.sign)} | ${formatHoraryDegree(house.degree)} |`).join('\n') ?? '';
  const voidOfCourse = chart.moonVoidOfCourse
    ? (chart.moonVoidOfCourse.effective
      ? 'Да, Луна без курса: сходящихся мажорных аспектов до выхода из знака нет.'
      : (chart.moonVoidOfCourse.voidOfCourse
        ? 'Формально да, но знак Луны входит в классические исключения (Телец, Рак, Стрелец, Рыбы).'
        : 'Нет: есть сходящийся мажорный аспект до выхода Луны из знака.'))
    : 'Недостаточно данных.';
  const link = chart.sourceLink && /^https:\/\/(?:www\.)?sotis-online\.(?:ru|com)\//.test(chart.sourceLink)
    ? chart.sourceLink : '';
  return `---\ntype: horary\ndate: ${JSON.stringify(chart.date)}\ntime: ${JSON.stringify(chart.time)}\nclient: ${JSON.stringify(client)}\nquestion: ${JSON.stringify(question || '')}\nrequest_fingerprint: ${JSON.stringify(fingerprint)}\nsource: "Sotis Online"\nsource_link: ${JSON.stringify(link)}\n---\n\n# Хорар на ${escapeText(chart.date)} ${escapeText(chart.time.slice(0, 5))}\n\n${question ? `## Вопрос\n\n${escapeText(question)}\n\n` : ''}## Исходные данные\n\n- **Момент:** ${escapeText(chart.date)} ${escapeText(chart.time)} (${formatHoraryTimezone(chart.timezone)})\n- **Место:** ${place}\n- **Координаты:** ${coordinates}\n- **Система домов:** ${escapeText(chart.housesSystem)}\n- **Асцендент:** ${ascendantHouse ? `${formatHoraryDegree(ascendantHouse.degree)} ${escapeText(ascendantHouse.sign)}` : `${formatHoraryDegree(chart.ascendant % 30)} ${escapeText(HORARY_SIGNS[Math.floor(chart.ascendant / 30)])}`}\n\n## Дома\n\n| Дом | Знак | Градус |\n| --- | --- | --- |\n${houseRows}\n${regioRows ? `\n## Дома Региомонтана\n\n| Дом | Знак | Градус |\n| --- | --- | --- |\n${regioRows}\n` : ''}\n## Планеты\n\n| Планета | Знак | Градус | Дом | Ретро |\n| --- | --- | --- | --- | --- |\n${planetRows}\n${speedRows ? `\n## Скорости планет\n\n| Планета | Скорость, °/сут | Движение | Дней до ингрессии |\n| --- | --- | --- | --- |\n${speedRows}\n` : ''}\n## Аспекты\n\n| Аспект | Точка A | Точка B | Орбис | Тип |\n| --- | --- | --- | --- | --- |\n${aspectRows || '| — | — | — | — |'}\n\n## Луна без курса\n\n${voidOfCourse}\n\n## Источник\n\n${link ? `- [Карта Sotis Online](${link})` : '- Ссылка на источник не сохранена.'}\n`;
}

export async function runHorary(input, { vault, fetchImpl = fetch }) {
  const client = await resolveClient(vault, input.client?.firstName, input.client?.lastName, input.client?.slug);
  if (client.isNew && client.similar.length && input.confirmNewClient !== true) {
    return {
      status: 'confirmation_required',
      reason: 'new_client',
      client: client.name,
      candidates: client.similar.map(({ slug, name }) => ({ slug, name })),
    };
  }
  let link;
  let date;
  let time;
  if (input.link) {
    const fromLink = horaryDateFromLink(input.link);
    link = sotisUrl(input.link).href;
    if (!fromLink) throw new Error('В ссылке Sotis нет даты и времени карты. Передайте данные хорара вручную.');
    ({ date, time } = fromLink);
  } else {
    link = horaryLinkFromRequest(input.request);
    ({ date, time } = input.request);
  }
  const question = typeof input.question === 'string' ? input.question.trim()
    : (typeof input.request?.question === 'string' ? input.request.question.trim() : '');
  const files = horaryPaths(vault, client.slug, date, time);
  const fingerprint = requestFingerprint({ source: 'sotis-online', link, question });
  const cache = await checkHoraryCache(files, fingerprint);
  if (cache === 'missing' && input.cacheAction === 'use_existing') {
    throw new Error('Сохранённых файлов хорара нет — выполните обычный расчёт.');
  }
  if (cache === 'match' && input.cacheAction !== 'replace') return { status: 'existing', reason: 'match', files };

  let resume = false;
  if (cache === 'unknown' && input.cacheAction === 'resume') {
    try {
      await access(files.note);
      return { status: 'confirmation_required', reason: 'note_exists', files };
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      resume = true;
    }
  }
  const conflict = (input.cacheAction === 'replace' && cache !== 'missing')
    || (cache !== 'missing' && cache !== 'match' && !resume);
  if (conflict && input.cacheAction === 'use_existing') return { status: 'existing', reason: cache, files };
  if (conflict && input.cacheAction !== 'replace') return { status: 'confirmation_required', reason: cache, files };

  await mkdir(path.dirname(files.snapshot), { recursive: true, mode: 0o700 });
  await mkdir(path.dirname(files.note), { recursive: true, mode: 0o700 });
  const stage = conflict ? await mkdtemp(path.join(files.client, '.staging-')) : null;
  const working = stage
    ? Object.fromEntries(['snapshot', 'note'].map((key) => [key, path.join(stage, path.basename(files[key]))]))
    : files;
  try {
    let chart;
    let chartSource;
    if (resume) {
      const saved = JSON.parse(await readFile(files.snapshot, 'utf8'));
      chart = saved.chart ?? saved;
      chartSource = 'cache';
    } else {
      chart = await fetchSotisHorary(link, fetchImpl);
      chartSource = 'api';
      if (input.request?.place && !chart.place) chart.place = input.request.place;
      if (Number.isFinite(input.request?.latitude)) chart.latitude = input.request.latitude;
      if (Number.isFinite(input.request?.longitude)) chart.longitude = input.request.longitude;
      if (chart.date !== date || chart.time.slice(0, 5) !== time.slice(0, 5)) {
        throw new Error('Sotis вернул карту на другое время. Проверьте ссылку или данные.');
      }
      const raw = `${JSON.stringify({ chart, fetchedAt: new Date().toISOString() }, null, 2)}\n`;
      try {
        await writeFile(working.snapshot, raw, { flag: stage ? 'w' : 'wx', mode: 0o600 });
      } catch (error) {
        if (error.code !== 'EEXIST') throw error;
        await writeFile(working.snapshot, raw, { mode: 0o600 });
      }
    }
    const note = renderHoraryNote({
      client: client.name,
      chart,
      fingerprint,
      question,
    });
    let noteSource = 'created';
    try {
      await writeFile(working.note, note, { flag: stage ? 'w' : 'wx', mode: 0o600 });
    } catch (error) {
      if (error.code !== 'EEXIST') throw error;
      noteSource = 'existing';
    }
    let backup;
    if (stage) {
      const history = path.join(files.client, '.history');
      await mkdir(history, { recursive: true, mode: 0o700 });
      backup = await mkdtemp(path.join(history, `${date}-${time.slice(0, 5).replace(':', '')}-`));
      for (const key of ['snapshot', 'note']) {
        try {
          await copyFile(files[key], path.join(backup, path.basename(files[key])));
        } catch (error) {
          if (error.code !== 'ENOENT') throw error;
        }
      }
      for (const key of ['snapshot', 'note']) await rename(working[key], files[key]);
      noteSource = 'replaced';
    }
    return {
      status: 'ok', files, ...(backup ? { backup } : {}),
      sources: { chart: chartSource, note: noteSource },
    };
  } finally {
    if (stage) await rm(stage, { recursive: true, force: true });
  }
}

function frontmatterValue(frontmatter, key) {
  const raw = frontmatter?.match(new RegExp(`^${key}:\\s*(.*)$`, 'm'))?.[1]?.trim();
  if (!raw) return '';
  if (raw.startsWith('"')) {
    try {
      return JSON.parse(raw);
    } catch {
      return raw.slice(1, -1);
    }
  }
  if (raw.startsWith("'") && raw.endsWith("'")) return raw.slice(1, -1);
  return raw;
}

export function renderHoraryDecodingNote({ client, date, time, question = '', fingerprint, body }) {
  if (!isISODate(date)) throw new Error('Некорректная дата хорара.');
  if (!isHoraryTime(time)) throw new Error('Некорректное время хорара.');
  if (typeof fingerprint !== 'string' || !/^[a-f0-9]{64}$/.test(fingerprint)) {
    throw new Error('Некорректный отпечаток хорарной карты.');
  }
  const text = typeof body === 'string' ? body.trim() : '';
  if (!text) throw new Error('Пустой текст расшифровки.');
  const stamp = `${date}-${time.slice(0, 5).replace(':', '')}`;
  const noteTime = time.length === 5 ? `${time}:00` : time;
  const title = text.startsWith('# ')
    ? ''
    : `# Расшифровка хорара на ${date} ${time.slice(0, 5)}\n\n`;
  return `---\ntype: horary-decoding\ndate: ${JSON.stringify(date)}\ntime: ${JSON.stringify(noteTime)}\nclient: ${JSON.stringify(client)}\nquestion: ${JSON.stringify(question || '')}\nsource: "[[${stamp}-Хорар]]"\nrequest_fingerprint: ${JSON.stringify(fingerprint)}\n---\n\n${title}${text}\n`;
}

export async function runHoraryDecoding(input, { vault }) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('Укажите данные расшифровки.');
  const client = await resolveClient(vault, input.client?.firstName, input.client?.lastName, input.client?.slug);
  if (client.isNew && client.similar.length && input.confirmNewClient !== true) {
    return {
      status: 'confirmation_required',
      reason: 'new_client',
      client: client.name,
      candidates: client.similar.map(({ slug, name }) => ({ slug, name })),
    };
  }
  const files = horaryDecodingPaths(vault, client.slug, input.date, input.time);
  let source;
  try {
    source = await readFile(files.source, 'utf8');
  } catch (error) {
    if (error.code === 'ENOENT') throw new Error('Сначала постройте хорарную карту: базовая заметка не найдена.');
    throw error;
  }
  const sourceFrontmatter = source.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
  const fingerprint = frontmatterValue(sourceFrontmatter, 'request_fingerprint');
  if (!/^[a-f0-9]{64}$/.test(fingerprint)) {
    throw new Error('В базовой заметке нет корректного request_fingerprint.');
  }
  if (input.request_fingerprint && input.request_fingerprint !== fingerprint) {
    throw new Error('Отпечаток расшифровки не совпадает с базовой картой.');
  }
  const question = typeof input.question === 'string'
    ? input.question.trim()
    : frontmatterValue(sourceFrontmatter, 'question');
  const note = renderHoraryDecodingNote({
    client: client.name || client.slug,
    date: input.date,
    time: input.time,
    question,
    fingerprint,
    body: input.body,
  });

  let previous = null;
  try {
    previous = await readFile(files.note, 'utf8');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  if (previous !== null) {
    const previousFrontmatter = previous.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
    const saved = frontmatterValue(previousFrontmatter, 'request_fingerprint');
    if (saved === fingerprint && input.cacheAction !== 'replace') {
      return { status: 'existing', reason: 'match', files };
    }
    if (input.cacheAction !== 'replace') {
      return { status: 'confirmation_required', reason: saved ? 'conflict' : 'unknown', files };
    }
  }

  await mkdir(path.dirname(files.note), { recursive: true, mode: 0o700 });
  let backup;
  if (previous !== null) {
    const history = path.join(files.client, '.history');
    await mkdir(history, { recursive: true, mode: 0o700 });
    backup = await mkdtemp(path.join(history, `${input.date}-${input.time.slice(0, 5).replace(':', '')}-decoding-`));
    await writeFile(path.join(backup, path.basename(files.note)), previous, { mode: 0o600 });
  }
  await writeFile(files.note, note, { mode: 0o600 });
  return {
    status: 'ok',
    files,
    ...(backup ? { backup } : {}),
    sources: { note: previous === null ? 'created' : 'replaced' },
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  try {
    let raw = '';
    process.stdin.setEncoding('utf8');
    for await (const chunk of process.stdin) {
      raw += chunk;
      if (raw.length > 1_000_000) throw new Error('Входной JSON слишком большой.');
    }
    let input;
    try {
      input = JSON.parse(raw);
    } catch {
      throw new Error('Передайте корректный JSON через стандартный ввод.');
    }
    const vault = path.join(path.dirname(fileURLToPath(import.meta.url)), 'astro-docs');
    let result;
    if (input.action === 'search_locality') {
      result = { status: 'ok', places: await searchLocalities(input.name) };
    } else if (input.action === 'utc_offsets') {
      result = { status: 'ok', offsets: utcOffsets(input.timeZone, input.date, input.time) };
    } else if (input.action === 'list_clients') {
      result = { status: 'ok', clients: await listClients(vault) };
    } else if (input.action === 'transit') {
      result = await runTransit(input, { vault, post: postAstro });
    } else if (input.action === 'horary') {
      result = await runHorary(input, { vault });
    } else if (input.action === 'horary_decoding') {
      result = await runHoraryDecoding(input, { vault });
    } else {
      throw new Error('Неизвестное действие агента.');
    }
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: 'error', message: error.message })}\n`);
    process.exitCode = 1;
  }
}
