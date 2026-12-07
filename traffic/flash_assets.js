/**
 * flash_assets.js - flash crowd of browser-like users: like flash.js, but every
 * HTML page also loads its same-site assets (CSS, JS, images), as a browser does.
 *
 * WHAT IT DOES, EXACTLY
 *   1. Same crowd as flash.js: ramps from 0 to VUS users over RISE seconds, holds
 *      until DURATION, closed-loop, think time in [THINK_MIN, THINK_MAX] seconds,
 *      same visit mix (search 40%, page 40%, rest 15%, feed 5%) and paths.
 *   2. For an HTML visit (search, page) the body is parsed and every same-site
 *      <link rel=stylesheet href>, <script src> and <img src> is fetched in one
 *      http.batch right after the page, like a browser does, so one user sends a
 *      burst of requests from one IP within about a second.
 *   3. Browser cache: each VU remembers the assets it has fetched and does not
 *      fetch them again during a visit. A visit lasts SESSION_PAGES pages on
 *      average; then the VU becomes a new visitor with an empty cache.
 *   4. Requests are tagged part=page or part=asset (k6 CSV extra_tags), so the
 *      page and asset requests can be counted apart. The check "page complete"
 *      passes only if the page and all its assets answer 200.
 *
 *   Why: flash.js sends one request per page, ~0.2 r/s per user, so a per-IP
 *   limit of 1 r/s never touches it. A browser-like user sends its page and
 *   assets together, which is what a per-IP limit sees in practice.
 *
 * TUNING PARAMETERS - DURATION, VUS, RISE and SESSION_PAGES can be overridden
 * with --env.
 *   BASE_URL       http://192.168.0.186   target host (tg.py sets it)
 *   DURATION       60                     total seconds
 *   VUS            330                    users in the crowd
 *   RISE           30                     seconds to go from 0 to VUS users
 *   SESSION_PAGES  5                      mean pages per visit before the cache resets
 *   THINK_MIN      2                      smallest delay between pages, seconds
 *   THINK_MAX      8                      largest delay between pages, seconds
 *   TIMEOUT        10000                  per-request timeout, milliseconds
 *
 * EXAMPLE RUN
 *   python3 tg.py --profile flash_assets --env DURATION=270 --env VUS=330
 */

import http from 'k6/http';
import { check, sleep } from 'k6';
import { parseHTML } from 'k6/html';

const BASE_URL = __ENV.BASE_URL || 'http://192.168.0.186';
const DURATION = parseInt(__ENV.DURATION || '60', 10);
const VUS = parseInt(__ENV.VUS || '330', 10);
const RISE = Math.min(parseInt(__ENV.RISE || '30', 10), DURATION);
const SESSION_PAGES = parseFloat(__ENV.SESSION_PAGES || '5');
const THINK_MIN = 2;
const THINK_MAX = 8;
const TIMEOUT = 10000;

const PATHS = {
  search: [
    '/?s=hello',
    '/?s=wordpress',
    '/?s=synthetic',
    '/?s=post',
    '/?s=synthetic&paged=2',
  ],
  page: ['/', '/sample-page/', '/author/admin/'],
  rest: ['/wp-json/', '/wp-json/wp/v2', '/wp-json/wp/v2/search?search=synthetic'],
  feed: ['/feed/', '/feed/atom/'],
};
const HTML_KINDS = ['search', 'page'];

const WEIGHTS = [
  ['search', 40],
  ['page', 40],
  ['rest', 15],
  ['feed', 5],
];

export const options = {
  scenarios: {
    crowd: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: `${RISE}s`, target: VUS },
        { duration: `${DURATION - RISE}s`, target: VUS },
      ],
      gracefulRampDown: '0s',
    },
  },
};

// Per-VU browser cache: asset URLs already fetched in this visit.
let cache = new Set();

function pickKind() {
  const total = WEIGHTS.reduce((sum, w) => sum + w[1], 0);
  let roll = Math.random() * total;
  for (const [kind, weight] of WEIGHTS) {
    roll -= weight;
    if (roll <= 0) {
      return kind;
    }
  }
  return 'page';
}

// throw: true plus catch, so a timeout is counted as failed without a warning line.
function getQuiet(url, params) {
  try {
    return http.get(url, Object.assign({ timeout: TIMEOUT, throw: true }, params));
  } catch (err) {
    return null;
  }
}

// Same-site asset URLs referenced by the page, made absolute, without duplicates.
function assetUrls(body) {
  const doc = parseHTML(body);
  const found = [];
  const add = (ref) => {
    if (!ref || ref.startsWith('data:')) {
      return;
    }
    let url = ref;
    if (ref.startsWith('//')) {
      url = BASE_URL.split(':')[0] + ':' + ref;
    } else if (ref.startsWith('/')) {
      url = BASE_URL + ref;
    }
    if (url.startsWith(BASE_URL) && !found.includes(url)) {
      found.push(url);
    }
  };
  doc.find('link[rel=stylesheet]').each((_, el) => add(el.getAttribute('href')));
  doc.find('script[src]').each((_, el) => add(el.getAttribute('src')));
  doc.find('img[src]').each((_, el) => add(el.getAttribute('src')));
  return found;
}

function fetchAssets(urls) {
  const todo = urls.filter((u) => !cache.has(u));
  if (todo.length === 0) {
    return true;
  }
  const params = { timeout: TIMEOUT, tags: { part: 'asset' }, responseType: 'none' };
  let responses;
  try {
    responses = http.batch(todo.map((u) => ['GET', u, null, params]));
  } catch (err) {
    return false;
  }
  let ok = true;
  responses.forEach((r, i) => {
    if (r && r.status === 200) {
      cache.add(todo[i]);
    } else {
      ok = false;
    }
  });
  return ok;
}

export default function () {
  const kind = pickKind();
  const path = PATHS[kind][Math.floor(Math.random() * PATHS[kind].length)];
  const html = HTML_KINDS.includes(kind);
  const res = getQuiet(BASE_URL + path, {
    tags: { part: 'page' },
    responseType: html ? 'text' : 'none',
  });
  const pageOk = Boolean(res) && res.status === 200;
  let assetsOk = true;
  if (pageOk && html && res.body) {
    assetsOk = fetchAssets(assetUrls(res.body));
  }
  check(res, {
    'status is 200': () => pageOk,
    'page complete': () => pageOk && assetsOk,
  });
  // End of visit: the next page comes from a new visitor with an empty cache.
  if (Math.random() < 1 / SESSION_PAGES) {
    cache = new Set();
  }
  sleep(THINK_MIN + Math.floor(Math.random() * (THINK_MAX - THINK_MIN + 1)));
}
