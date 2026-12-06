import http from 'k6/http';
import exec from 'k6/execution';

const BASE_URL = (__ENV.EVAL_BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const BASE_RATE = parseInt(__ENV.EVAL_BASE_RATE || '10', 10);
const PEAK_RATE = parseInt(__ENV.EVAL_PEAK_RATE || '100', 10);
const PREALLOCATED_VUS = parseInt(__ENV.EVAL_PREALLOCATED_VUS || '40', 10);
const MAX_VUS = parseInt(__ENV.EVAL_MAX_VUS || '400', 10);
const MODE = __ENV.EVAL_MODE || 'mix';
const REQ_TIMEOUT = __ENV.EVAL_TIMEOUT || '15s';
const TOKENS_FILE = __ENV.EVAL_TOKENS_FILE || '';

const users = TOKENS_FILE ? JSON.parse(open(TOKENS_FILE)) : [];

export const options = {
  scenarios: {
    spike_pre: {
      executor: 'constant-arrival-rate',
      rate: BASE_RATE,
      timeUnit: '1s',
      duration: '30s',
      preAllocatedVUs: PREALLOCATED_VUS,
      maxVUs: MAX_VUS,
      startTime: '0s',
      gracefulStop: '2s',
      tags: { phase: 'measure', step: 'spike_pre' },
    },
    spike_peak: {
      executor: 'constant-arrival-rate',
      rate: PEAK_RATE,
      timeUnit: '1s',
      duration: '30s',
      preAllocatedVUs: PREALLOCATED_VUS,
      maxVUs: MAX_VUS,
      startTime: '30s',
      gracefulStop: '2s',
      tags: { phase: 'measure', step: 'spike_peak' },
    },
    spike_post: {
      executor: 'constant-arrival-rate',
      rate: BASE_RATE,
      timeUnit: '1s',
      duration: '60s',
      preAllocatedVUs: PREALLOCATED_VUS,
      maxVUs: MAX_VUS,
      startTime: '60s',
      gracefulStop: '10s',
      tags: { phase: 'measure', step: 'spike_post' },
    },
  },
  discardResponseBodies: true,
};

export default function () {
  const iter = exec.scenario.iterationInTest;
  const u = users.length > 0 ? users[iter % users.length] : null;
  const headers = u ? { Authorization: `Bearer ${u.token}`, 'Accept-Encoding': 'identity' } : {};
  const stepName = exec.scenario.name;

  let url = `${BASE_URL}/users/me`;
  let ep = 'users_me';
  if (MODE === 'mix') {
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
    tags: { phase: 'measure', endpoint: ep, step: stepName },
  });
}
