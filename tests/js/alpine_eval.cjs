// Runs a function body against the real RomHoard Alpine stores and prints its
// return value as JSON. Used by pytest to evaluate Alpine expressions from
// rendered templates exactly as the browser would.
//
// Usage: echo '{"code": "return $store.transferConfig.type;"}' | node tests/js/alpine_eval.cjs
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const stores = new Map();
const listeners = new Map();
const element = () => ({
    dataset: {}, children: [], style: {},
    classList: { add() {}, remove() {} },
    append() {}, replaceChildren() {},
});
const context = {
    document: {
        cookie: '', body: { style: {} }, documentElement: { dataset: {} },
        createElement: element,
        addEventListener(name, callback) { listeners.set(name, callback); },
        dispatchEvent() {},
        getElementById: element,
        querySelectorAll: () => [],
    },
    localStorage: { getItem() { return null; } },
    matchMedia() { return { matches: false, addEventListener() {} }; },
    addEventListener() {},
    CustomEvent: class {},
    console, setTimeout, clearTimeout,
    Alpine: { store(name, value) {
        if (value !== undefined) stores.set(name, value);
        return stores.get(name);
    } },
};
context.window = context;
vm.createContext(context);
for (const file of ['romhoard-utils.js', 'alpine-app.js']) {
    vm.runInContext(fs.readFileSync(path.join(root, 'static/js', file), 'utf8'), context);
}
listeners.get('alpine:init')();

const { code } = JSON.parse(fs.readFileSync(0, 'utf8'));
const $store = new Proxy({}, { get: (_, name) => stores.get(name) });
process.stdout.write(JSON.stringify(new Function('$store', code)($store)));
