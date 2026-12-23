import http from 'k6/http';
import { check } from 'k6';

const BASE = __ENV.BASE_URL || 'http://127.0.0.1:18081';
const ACCOUNTS = Number(__ENV.ACCOUNTS || 16);
const VUS = Number(__ENV.VUS || 16);
const DURATION = __ENV.DURATION || '5s';

export const options = {
  vus: VUS,
  duration: DURATION,
  thresholds: {
    http_req_failed: ['rate<0.02'],
    http_req_duration: ['p(95)<1500'],
  },
};

export function setup() {
  const res = http.get(`${BASE}/admin/summary`);
  if (res.status !== 200) throw new Error(`summary setup failed: ${res.status}`);
  return { before: res.json() };
}

function randInt(min, max) {
  return Math.floor(Math.random() * (max - min + 1)) + min;
}

const MIX = __ENV.MIX || 'mixed';

export default function () {
  let mode = 'mixed';
  if (MIX === 'transfers') mode = 'transfer';
  else if (MIX === 'writes') mode = (__ITER % 2 === 0) ? 'transfer' : 'order';
  else if (MIX === 'orders') mode = 'order';
  else if (MIX === 'reads') mode = (__ITER % 2 === 0) ? 'get_account' : 'get_user';
  else mode = (__ITER % 5 === 0) ? 'get_account' : (__ITER % 5 === 1) ? 'order' : (__ITER % 5 === 2) ? 'get_user' : 'transfer';
  if (mode === 'get_account') {
    const id = randInt(1, ACCOUNTS);
    const r = http.get(`${BASE}/accounts/${id}`);
    check(r, { 'get account 200': (x) => x.status === 200 });
  } else if (mode === 'order') {
    const orderId = __VU * 10000000 + __ITER * 10 + 1; // fresh DB per load-test run
    const body = JSON.stringify({ id: orderId, user_id: randInt(1, ACCOUNTS), item: 'load-item', qty: 1 });
    const r = http.post(`${BASE}/orders`, body, { headers: { 'Content-Type': 'application/json' } });
    check(r, { 'create order 200': (x) => x.status === 200 });
  } else if (mode === 'get_user') {
    const id = randInt(1, ACCOUNTS);
    const r = http.get(`${BASE}/users/${id}`);
    check(r, { 'get user 200': (x) => x.status === 200 });
  } else {
    let from = randInt(1, ACCOUNTS);
    let to = randInt(1, ACCOUNTS);
    if (from === to) to = (to % ACCOUNTS) + 1;
    const body = JSON.stringify({ from_id: from, to_id: to, amount: 1 });
    const r = http.post(`${BASE}/transfer`, body, { headers: { 'Content-Type': 'application/json' } });
    check(r, { 'transfer 200': (x) => x.status === 200 });
  }
}

export function teardown(data) {
  const res = http.get(`${BASE}/admin/summary`);
  if (res.status !== 200) throw new Error(`summary teardown failed: ${res.status}`);
  const after = res.json();
  if (after.total_balance !== data.before.total_balance) {
    throw new Error(`balance conservation failed: before=${data.before.total_balance} after=${after.total_balance}`);
  }
  console.log(`summary before=${JSON.stringify(data.before)} after=${JSON.stringify(after)}`);
}
