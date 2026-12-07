/**
 * flash.js - flash crowd: many ordinary users at once, no attack behavior.
 *
 * WHAT IT DOES, EXACTLY
 *   1. Ramps from 0 to VUS users over RISE seconds, then holds VUS until DURATION
 *      ends (ramping-vus). Each user is closed-loop: it waits for its response,
 *      then thinks, like browse.js.
 *   2. Every VU repeats: pick a kind of visit by weight (search 40%, page 40%,
 *      rest 15%, feed 5%), pick a path from that kind uniformly, GET it with a
 *      TIMEOUT, check status 200, sleep a whole number of seconds in
 *      [THINK_MIN, THINK_MAX].
 *   3. The mix leans on the heavier PHP endpoints: search and full pages
 *      (~50-60 ms of PHP each), instead of browse's cheap REST calls.
 *   4. Per user it is as gentle as browse (~0.2 r/s); only the crowd size
 *      makes it heavy. With k6 --local-ips each VU uses one alias, so per IP it
 *      stays far below the per-IP limits: what it hits in the restricted profile
 *      is the global gate (php_gate, 50 r/s) and the smaller PHP pool.
 *
 *   Expected load with the defaults: 330 VUs / (avg 5 s think + ~0.06 s request)
 *   = ~65 r/s once the crowd is in: above restricted capacity (3 workers ~50 r/s,
 *   gate 50 r/s), below default capacity (5 workers ~85 r/s). Calibrate VUS
 *   against a default-only run: these capacities are estimates from idle timings.
 *
 * TUNING PARAMETERS - DURATION, VUS and RISE can be overridden with --env.
 *   BASE_URL      http://192.168.0.186   target host (tg.py sets it)
 *   DURATION      60                     total seconds, "60" or "60s"
 *   VUS           330                    users in the crowd
 *   RISE          30                     seconds to go from 0 to VUS users
 *   THINK_MIN     2                      smallest delay between requests, seconds
 *   THINK_MAX     8                      largest delay between requests, seconds
 *   TIMEOUT       10000                  per-request timeout, milliseconds
 *
 * EXAMPLE RUN
 *   python3 tg.py --profile flash --env DURATION=270 --env VUS=330
 *
 * PATHS: every path answers 200 directly (no redirects), checked on egs.
 */

import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://192.168.0.186';
const DURATION = parseInt(__ENV.DURATION || '60', 10);
const VUS = parseInt(__ENV.VUS || '330', 10);
const RISE = Math.min(parseInt(__ENV.RISE || '30', 10), DURATION);
const THINK_MIN = 2;
const THINK_MAX = 8;
const TIMEOUT = 10000;

const PATHS = {
  // WordPress search runs a LIKE query over every post: the heaviest page here.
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
  discardResponseBodies: true,
};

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
function getQuiet(url) {
  try {
    return http.get(url, { timeout: TIMEOUT, throw: true });
  } catch (err) {
    return null;
  }
}

export default function () {
  const kind = pickKind();
  const path = PATHS[kind][Math.floor(Math.random() * PATHS[kind].length)];
  const res = getQuiet(BASE_URL + path);
  check(res, {
    'status is 200': (r) => Boolean(r) && r.status === 200,
  });
  sleep(THINK_MIN + Math.floor(Math.random() * (THINK_MAX - THINK_MIN + 1)));
}
