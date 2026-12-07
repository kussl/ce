/**
 * browse.js - benign browsing profile: 50 users browse the site for 5 minutes.
 *
 * WHAT IT DOES, EXACTLY
 *   1. Starts 50 VUs at once (constant VUs, no ramp-up) and runs them for DURATION.
 *   2. Every VU repeats this loop until the 5 minutes are over:
 *        a. pick a kind of visit by weight: page 45%, rest 40%, search 10%, feed 5%
 *        b. pick a path uniformly at random from that kind's list
 *        c. GET BASE_URL + path with a TIMEOUT (one request per iteration)
 *        d. check the response is status 200; failures are reported in the
 *           "checks" section of the summary and counted in http_req_failed
 *        e. sleep a random whole number of seconds between THINK_MIN and THINK_MAX
 *   3. Response bodies are discarded (discardResponseBodies) to keep memory low;
 *      status code and timings are still recorded.
 *   4. Requests use throw: true and are caught, so a timeout does not print a
 *      "Request Failed" warning line; it is still counted as a failed request.
 *   5. Nothing else: no warm-up, no attack phase, no ramp, no writes to disk.
 *
 *   Expected load with the defaults: 300s / (avg 5s think + ~0.06s request)
 *   = ~59 iterations per VU = ~2,950 requests total = ~9.8 req/s.
 *
 * TUNING PARAMETERS - change them here. BASE_URL is the only one tg.py overrides
 *   (it sends -e BASE_URL=<--base-url>), the rest are edit-here constants.
 *   BASE_URL      http://192.168.0.186   target host, override with -e BASE_URL=...
 *   DURATION      1m                     how long every VU browses; tg.py can
 *                                        override it with --env DURATION=3m
 *   VUS           50                     number of concurrent users
 *   THINK_MIN     2                      smallest delay between requests, seconds
 *   THINK_MAX     8                      largest delay between requests, seconds
 *   TIMEOUT       10000                  per-request timeout, milliseconds (k6 wants ms)
 *   W_PAGE        45                     weight of page visits
 *   W_REST        40                     weight of wp-json API visits
 *   W_SEARCH      10                     weight of search visits
 *   W_FEED        5                      weight of feed visits
 *   START_DELAY   0                      wait this many seconds before browsing starts
 *
 * EXAMPLE RUN
 *   python3 tg.py --profile browse
 *   k6 run browse.js
 *   k6 run -e BASE_URL=http://192.168.0.186 browse.js
 *
 * PATHS below come from endpoints.csv; edit them if the site changes.
 * Heads up: on the current egs build these rest paths answer with a fast 503
 * (~7 ms): /wp-json/wp/v2/posts, /wp-json/wp/v2/pages, /wp-json/wp/v2/categories,
 * /wp-json/wp/v2/types. They are kept in the list because a real visitor does
 * hit them; drop them from PATHS.rest for a clean benign run.
 *
 * NO REDIRECTS: every path in PATHS answers 200 on the first request. On this egs
 * build a single post permalink (/2026-12-01/hello-world/, /2026-12-02/synthetic-
 * post-1000/, ...) answers 301 that redirects back to itself, and /feed/rss2/
 * answers 301 to /feed/, so each of those visits is two requests in nginx's log.
 * They are replaced by direct urls that answer 200 straight away: /author/admin/
 * in the post slot and /feed/atom/ in the second feed slot.
 */

import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://192.168.0.186';
const DURATION = __ENV.DURATION || '1m';
const VUS = 50;
const THINK_MIN = 2;
const THINK_MAX = 8;
const TIMEOUT = 10000;
const START_DELAY = 0;

const PATHS = {
  page: ['/', '/sample-page/', '/author/admin/'],
  rest: [
    '/wp-json/',
    '/wp-json/wp/v2',
    '/wp-json/wp/v2/posts',
    '/wp-json/wp/v2/pages',
    '/wp-json/wp/v2/categories',
    '/wp-json/wp/v2/navigation',
    '/wp-json/wp/v2/types',
    '/wp-json/wp/v2/wp_pattern_category',
  ],
  search: ['/?s=hello', '/?s=wordpress', '/?s=plugins'],
  feed: ['/feed/', '/feed/atom/'],
};

const WEIGHTS = [
  ['page', 45],
  ['rest', 40],
  ['search', 10],
  ['feed', 5],
];

export const options = {
  scenarios: {
    browsing: {
      executor: 'constant-vus',
      vus: VUS,
      duration: DURATION,
      startTime: `${START_DELAY}s`,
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

// getQuiet is http.get with throw: true: k6 raises an error instead of logging a
// "Request Failed" warning for every timeout, and we turn that error into null.
// The request is still recorded in http_reqs and http_req_failed.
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
