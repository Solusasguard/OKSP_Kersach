import http from 'k6/http';
import { Counter } from 'k6/metrics';

const backends = [new Counter('api1_ok'), new Counter('api2_ok')];
const invalid = new Counter('unexpected_response');
http.setResponseCallback(http.expectedStatuses(200));

export const options = {
  discardResponseBodies: true,
  summaryTrendStats: ['med', 'p(95)', 'max'],
  scenarios: {summary: {
    executor: 'constant-arrival-rate', rate: Number(__ENV.RATE), timeUnit: '1s',
    duration: __ENV.DURATION, preAllocatedVUs: 64, maxVUs: 128, gracefulStop: '10s',
  }},
};

export default function () {
  const res = http.get(`${__ENV.BASE_URL}/api/summary`, {timeout: '8s', redirects: 0});
  const addr = res.headers['X-Backend'];
  backends[0].add(Number(res.status === 200 && addr === __ENV.API1));
  backends[1].add(Number(res.status === 200 && addr === __ENV.API2));
  invalid.add(Number(res.status !== 200 || (addr !== __ENV.API1 && addr !== __ENV.API2)));
}
