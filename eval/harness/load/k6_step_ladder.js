import http from 'k6/http';
import exec from 'k6/execution';

const BASE_URL = (__ENV.EVAL_BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const RATE = parseInt(__ENV.EVAL_RATE || '10', 10);
const DURATION = __ENV.EVAL_DURATION || '60s';
const WARMUP_DURATION = __ENV.EVAL_WARMUP_DURATION || '0s';
const PREALLOCATED_VUS = parseInt(__ENV.EVAL_PREALLOCATED_VUS || '20', 10);
const MAX_VUS = parseInt(__ENV.EVAL_MAX_VUS || '250', 10);
const STEP_LABEL = __ENV.EVAL_STEP_LABEL || `r${RATE}`;
const MODE = __ENV.EVAL_MODE || 'users_me'; // 'users_me', 'mix', 'meetings_list', 'meeting_detail'
const REQ_TIMEOUT = __ENV.EVAL_TIMEOUT || '15s';
const TOKENS_FILE = __ENV.EVAL_TOKENS_FILE || '';

const users = TOKENS_FILE ? JSON.parse(open(TOKENS_FILE)) : [];

const scenarios = {};
if (WARMUP_DURATION && WARMUP_DURATION !== '0s') {
  scenarios.warmup = {
    executor: 'constant-arrival-rate',
    rate: RATE,
    timeUnit: '1s',
    duration: WARMUP_DURATION,
    preAllocatedVUs: PREALLOCATED_VUS,
    maxVUs: MAX_VUS,
    startTime: '0s',
    gracefulStop: '5s',
    tags: { phase: 'warmup', step: STEP_LABEL },
  };
}

scenarios.measure = {
  executor: 'constant-arrival-rate',
  rate: RATE,
  timeUnit: '1s',
  duration: DURATION,
  preAllocatedVUs: PREALLOCATED_VUS,
  maxVUs: MAX_VUS,
  startTime: WARMUP_DURATION && WARMUP_DURATION !== '0s' ? WARMUP_DURATION : '0s',
  gracefulStop: '10s',
  tags: { phase: 'measure', step: STEP_LABEL },
};

export const options = {
  scenarios,
  discardResponseBodies: true,
};

export default function () {
  const iter = exec.scenario.iterationInTest;
  const u = users.length > 0 ? users[iter % users.length] : null;
  const headers = u ? { Authorization: `Bearer ${u.token}`, 'Accept-Encoding': 'identity' } : {};
  const phase = exec.scenario.name === 'warmup' ? 'warmup' : 'measure';

  let url = `${BASE_URL}/users/me`;
  let ep = 'users_me';

  if (MODE === 'meetings_list') {
    url = `${BASE_URL}/meetings`;
    ep = 'meetings_list';
  } else if (MODE === 'meeting_detail') {
    const mid = u && u.meeting_id ? u.meeting_id : '';
    url = `${BASE_URL}/meetings/${mid}`;
    ep = 'meeting_detail';
  } else if (MODE === 'mix') {
    const r = iter % 10;
    if (r < 5) {
      url = `${BASE_URL}/users/me`;
      ep = 'users_me';
    } else if (r < 8) {
      const mid = u && u.meeting_id ? u.meeting_id : '';
      url = `${BASE_URL}/meetings/${mid}`;
      ep = 'meeting_detail';
    } else {
      url = `${BASE_URL}/meetings`;
      ep = 'meetings_list';
    }
  }

  http.get(url, {
    headers,
    timeout: REQ_TIMEOUT,
    tags: { phase, endpoint: ep, step: STEP_LABEL },
  });
}
