/* k6 workload for a dedicated, authorized Minty test environment with synthetic sessions. */
import http from 'k6/http';
import { check, sleep } from 'k6';
import { scenario, vu } from 'k6/execution';

const origin = (__ENV.MINTY_LOAD_ORIGIN || '').replace(/\/$/, '');
if (__ENV.MINTY_LOAD_ISOLATED !== 'yes' || !/^https?:\/\/[^\s/@?#]+$/.test(origin)) {
  throw new Error('Set MINTY_LOAD_ISOLATED=yes and MINTY_LOAD_ORIGIN for the dedicated test environment.');
}

const writeSales = __ENV.MINTY_LOAD_WRITES === 'yes';
const fixtures = JSON.parse(open(__ENV.MINTY_LOAD_FIXTURES || './synthetic-sessions.json'));
if (!Array.isArray(fixtures) || fixtures.length === 0 || fixtures.some(row =>
  !row.sessionid || !row.outlet_id || (writeSales && (!row.item_id || !row.cash_method_id || !row.cash_name))
)) {
  throw new Error('Provide an array of synthetic session and outlet fixtures, plus item and Cash method for writes.');
}

export const options = {
  scenarios: {
    workspace: {
      executor: 'constant-vus', vus: Number(__ENV.MINTY_LOAD_VUS || 50),
      duration: __ENV.MINTY_LOAD_DURATION || '3m', gracefulStop: '30s',
    },
  },
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  thresholds: {
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    'http_req_duration{route:catalogue}': ['p(95)<300'],
    ...(writeSales ? {
      'http_req_duration{route:draft}': ['p(95)<500'],
      'http_req_duration{route:checkout}': ['p(95)<1000'],
    } : {}),
  },
};

const main = '/main/';
const requireOk = (response, route) => check(response, {[`${route} returns HTTP 200`]: result => result.status === 200});
const routes = ['dashboard', 'orders', 'kitchen', 'invoices', 'payments', 'reports'];
const ticket = () => 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, letter => {
  const value = Math.floor(Math.random() * 16);
  return (letter === 'x' ? value : ((value & 3) | 8)).toString(16);
});

export default function () {
  const row = fixtures[(vu.idInTest - 1) % fixtures.length];
  const iteration = scenario.iterationInTest;
  const params = (route, headers = {}) => ({
    redirects: 0, timeout: '12s',
    cookies: {sessionid: row.sessionid},
    headers, tags: {name: route, route},
  });

  const catalogue = http.get(`${origin}${main}pos/products/?outlet_id=${encodeURIComponent(row.outlet_id)}`, params('catalogue'));
  if (!requireOk(catalogue, 'catalogue')) {
    sleep(2);
    return;
  }

  if (iteration % 5 === 0) {
    const route = routes[Math.floor(iteration / 5) % routes.length];
    requireOk(http.get(`${origin}${main}${route}/`, params(route)), route);
  }

  // One Cash sale and exact replay per 20 iterations in the write scenario.
  if (writeSales && iteration % 20 === 0) {
    const shell = http.get(origin + main + 'pos/', params('pos'));
    if (!requireOk(shell, 'pos')) {
      sleep(2);
      return;
    }

    const csrf = http.cookieJar().cookiesForURL(origin + main).csrftoken?.[0];
    if (!check(csrf, {'POS provides a CSRF cookie': value => Boolean(value)})) {
      sleep(2);
      return;
    }

    const headers = {'Content-Type': 'application/json', 'X-CSRFToken': csrf, Origin: origin};
    const post = (path, body, route) => http.post(
      origin + main + path, JSON.stringify(body), params(route, headers),
    );
    const cart = {id: ticket(), outlet_id: String(row.outlet_id), mode: 'walk_in', status: 'draft',
      items: [{id: row.item_id, quantity: 1}]};
    const draft = post('pos/drafts/save/', cart, 'draft');

    if (requireOk(draft, 'draft')) {
      const quote = post('pos/quote/', cart, 'quote');
      if (requireOk(quote, 'quote')) {
        const payload = {...cart, version: draft.json('version'), confirmed: true,
          quote_fingerprint: quote.json('quote_fingerprint'), payments: [{
            method_id: String(row.cash_method_id), name: row.cash_name, category: 'cash',
            amount: quote.json('total'), received: quote.json('total'),
          }]};
        const sale = post('pos/checkout/', payload, 'checkout');
        if (requireOk(sale, 'checkout')) {
          const replay = post('pos/checkout/', payload, 'replay');
          if (requireOk(replay, 'replay')) {
            check(replay, {'replay identifies the same sale': result =>
              result.json('replayed') === true && result.json('id') === sale.json('id')});
          }
        }
      }
    }
  }
  sleep(2);
}
