// Runs a function body against the real RomHoard Alpine stores and prints its
// return value as JSON. Used by pytest to evaluate Alpine expressions from
// rendered templates exactly as the browser would.
//
// Usage: echo '{"code": "return $store.transferConfig.type;"}' | node tests/js/alpine_eval.cjs
const fs = require('node:fs');
const { loadApp } = require('./app_harness.cjs');

const { stores } = loadApp();
const { code } = JSON.parse(fs.readFileSync(0, 'utf8'));
const $store = new Proxy({}, { get: (_, name) => stores.get(name) });
process.stdout.write(JSON.stringify(new Function('$store', code)($store)));
