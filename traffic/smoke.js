/**
 * smoke.js - is the host up? 1 user makes 5 requests and stops.
 *
 * WHAT IT DOES, EXACTLY
 *   1. Starts 1 VU, runs it ITERATIONS times (sequentially), then stops.
 *   2. Each iteration GETs one path from PATHS in order, then sleeps THINK seconds.
 *   3. Checks every response is status 200; failures show up in the summary checks.
 *   4. Nothing else: no ramp, no concurrency, no writes to disk.
 *   5. Requests use throw: true and are caught, so a timeout does not print a
 *      "Request Failed" warning line. The failed request is still counted in
 *      http_reqs, http_req_failed and the checks.
 *
 * TUNING PARAMETERS - change them here. BASE_URL is the only one tg.py overrides
 *   (it sends -e BASE_URL=<--base-url>), the rest are edit-here constants.
 *   BASE_URL    http://192.168.0.186   target host, override with -e BASE_URL=...
 *   VUS         1                      number of users
 *   ITERATIONS  5                      requests per user
 *   THINK       0.5                    delay between requests, seconds
 *   TIMEOUT     10000                  per-request timeout, milliseconds (k6 wants ms)
 *
 * EXAMPLE RUN
 *   python3 tg.py --profile smoke
 *   k6 run smoke.js
 *   k6 run -e BASE_URL=http://192.168.0.186 smoke.js
 */

import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://192.168.0.186';
const VUS = 1;
const ITERATIONS = 5;
const THINK = 0.5;
const TIMEOUT = 10000;

const PATHS = ['/', '/feed/', '/wp-json/', '/wp-json/wp/v2/posts', '/2026-12-01/hello-world/'];

export const options = {
  vus: VUS,
  iterations: ITERATIONS,
  discardResponseBodies: true,
};

let counter = 0;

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
  const path = PATHS[counter++ % PATHS.length];
  const res = getQuiet(BASE_URL + path);

  check(res, {
    'status is 200': (r) => Boolean(r) && r.status === 200,
  });

  sleep(THINK);
}
