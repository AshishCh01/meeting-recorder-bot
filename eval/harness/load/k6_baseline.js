import http from 'k6/http';
import exec from 'k6/execution';

const BASE_URL = (__ENV.EVAL_BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const TARGET_PATH = __ENV.EVAL_PATH || '/health';
const METHOD = (__ENV.EVAL_METHOD || 'GET').toUpperCase();
const BODY = __ENV.EVAL_BODY || '';
const EP_LABEL = __ENV.EVAL_ENDPOINT_LABEL || TARGET_PATH;
const WARMUP = parseInt(__ENV.EVAL_WARMUP || '15', 10);
const SAMPLES = parseInt(__ENV.EVAL_SAMPLES || '300', 10);
const REQ_TIMEOUT = __ENV.EVAL_TIMEOUT || '30s';
const TOKENS_FILE = __ENV.EVAL_TOKENS_FILE || '';
const EXTRA_HEADERS = __ENV.EVAL_HEADERS_JSON ? JSON.parse(__ENV.EVAL_HEADERS_JSON) : {};

const tokens = TOKENS_FILE ? JSON.parse(open(TOKENS_FILE)) : [];

export const options = {
  scenarios: {
    baseline: {
      executor: 'per-vu-iterations',
      vus: 1,
      iterations: WARMUP + SAMPLES,
      maxDuration: '30m',
    },
  },
  discardResponseBodies: true,
};

export default function () {
  const iter = exec.scenario.iterationInTest;
  const phase = iter < WARMUP ? 'warmup' : 'measure';
  const headers = Object.assign({}, EXTRA_HEADERS);

  let reqPath = TARGET_PATH;
  if (tokens.length > 0) {
    const entry = tokens[iter % tokens.length];
    if (typeof entry === 'string') {
      headers['Authorization'] = `Bearer ${entry}`;
    } else {
      headers['Authorization'] = `Bearer ${entry.token}`;
      if (reqPath.includes('{meeting_id}') && entry.meeting_id) {
        reqPath = reqPath.replace('{meeting_id}', entry.meeting_id);
      }
    }
  }

  let bodyStr = BODY;
  if (bodyStr && bodyStr.includes('{seq}')) {
    bodyStr = bodyStr.replace('{seq}', String(iter));
  }

  const params = {
    headers,
    timeout: REQ_TIMEOUT,
    tags: { phase, endpoint: EP_LABEL, step: 'baseline' },
  };

  if (METHOD === 'POST') {
    if (!headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
    http.post(`${BASE_URL}${reqPath}`, bodyStr, params);
  } else {
    http.get(`${BASE_URL}${reqPath}`, params);
  }
}
