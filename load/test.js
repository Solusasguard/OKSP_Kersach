import http from 'k6/http';

// Базовый URL API (без завершающего слэша)
const BASE_URL = (__ENV.BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');

// Сценарий: mixed (смешанный профиль) или heavy (только GET /api/summary)
const SCENARIO = (__ENV.SCENARIO || 'mixed').toLowerCase();
if (SCENARIO !== 'mixed' && SCENARIO !== 'heavy') {
  throw new Error(`Неизвестный SCENARIO="${__ENV.SCENARIO}". Допустимо: mixed, heavy.`);
}

// Открытая модель нагрузки: число итераций в секунду и длительность
const RATE = Number(__ENV.RATE || 10);
const DURATION = __ENV.DURATION || '1m';
if (!Number.isFinite(RATE) || RATE <= 0) {
  throw new Error(`Некорректный RATE="${__ENV.RATE}". Ожидается положительное число.`);
}

// POST /api/checkouts возвращает 201 при успешной выдаче и 403, если экземпляр
// занят или у читателя есть долги. Оба статуса — ожидаемый результат бизнес-логики.
http.setResponseCallback(http.expectedStatuses(200, 201, 403));

const arrival = {
  executor: 'constant-arrival-rate',
  rate: RATE,
  timeUnit: '1s',
  duration: DURATION,
  preAllocatedVUs: 50,
  maxVUs: 500,
};

export const options = {
  scenarios:
    SCENARIO === 'mixed'
      ? { mixed: { ...arrival, exec: 'mixed' } }
      : { heavy: { ...arrival, exec: 'heavy' } },
  thresholds: {
    http_req_duration: ['p(95)<500'],
    http_req_failed: ['rate<0.01'],
  },
};

function randomInt(min, max) {
  return Math.floor(Math.random() * (max - min + 1)) + min;
}

function getBooks() {
  const page = randomInt(1, 500);
  http.get(`${BASE_URL}/api/books?page=${page}&size=20`);
}

function createCheckout() {
  // Рабочее наполнение (working): copy_id 1..30000, reader_id 1..3000
  const copyId = randomInt(1, 30000);
  const readerId = randomInt(1, 3000);
  http.post(`${BASE_URL}/api/checkouts?copy_id=${copyId}&reader_id=${readerId}`);
}

function getSummary() {
  http.get(`${BASE_URL}/api/summary`);
}

// Смешанный профиль: 75% — список книг, 20% — выдача, 5% — сводка
export function mixed() {
  const r = Math.random();
  if (r < 0.75) {
    getBooks();
  } else if (r < 0.95) {
    createCheckout();
  } else {
    getSummary();
  }
}

// Тяжёлый профиль: только самый тяжёлый эндпоинт
export function heavy() {
  getSummary();
}
