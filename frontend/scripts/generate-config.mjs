// Build step for a separately hosted frontend: writes ../config.js from API_BASE_URL.
// Dependency-free, Node >= 18. Usage: API_BASE_URL=https://api.example.com node frontend/scripts/generate-config.mjs
// Unset/empty API_BASE_URL -> same-origin mode (apiBase ""). Invalid value -> exit 1.
import { writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);

function fail(message) {
  console.error('generate-config: ' + message);
  process.exit(1);
}

function normalise(raw) {
  let url;
  try { url = new URL(raw); } catch { fail('API_BASE_URL is not a valid absolute URL.'); }
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && LOCAL_HOSTS.has(url.hostname))) {
    fail('API_BASE_URL must use https:// (http:// is only allowed for localhost, 127.0.0.1 and [::1]).');
  }
  if (url.username || url.password) fail('API_BASE_URL must not contain a username or password.');
  if (url.search || url.hash) fail('API_BASE_URL must not contain a query string or fragment.');
  if (url.pathname !== '/' && url.pathname !== '') fail('API_BASE_URL must be an origin only, without a path (e.g. https://api.example.com).');
  if (/[\s"'\<>]/.test(raw.trim())) fail('API_BASE_URL contains illegal characters.');
  return url.origin;
}

const raw = (process.env.API_BASE_URL || '').trim();
let apiBase = '';
if (raw === '') {
  console.log('generate-config: API_BASE_URL is not set; using same-origin mode (apiBase "").');
} else {
  apiBase = normalise(raw);
  console.log('generate-config: apiBase = ' + apiBase);
}

const target = fileURLToPath(new URL('../config.js', import.meta.url));
writeFileSync(target, 'window.AISLOP_CONFIG = Object.freeze(' + JSON.stringify({ apiBase }) + ');\n', 'utf8');
console.log('generate-config: wrote ' + target);
