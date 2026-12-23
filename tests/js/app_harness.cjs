// Loads the real RomHoard scripts into a small fake browser, so tests drive the
// actual Alpine stores and document event handlers.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');

class FakeEvent {
    constructor(type, options = {}) {
        this.type = type;
        this.bubbles = Boolean(options.bubbles);
        this.detail = options.detail;
    }
}

function fakeElement(properties = {}) {
    const classes = new Set(properties.classes || []);
    return {
        id: '', dataset: {}, style: {}, children: [], textContent: '', innerHTML: '', checked: false,
        classList: {
            add: (name) => classes.add(name),
            remove: (name) => classes.delete(name),
            contains: (name) => classes.has(name),
            toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
        },
        append(...children) { this.children.push(...children); },
        replaceChildren(...children) { this.children = children; },
        matches(selector) { return selector.startsWith('.') ? classes.has(selector.slice(1)) : `#${this.id}` === selector; },
        closest() { return null; },
        contains(other) { return other === this || this.children.includes(other); },
        ...properties,
    };
}

/** A `fetch` reply: objects become JSON, strings an HTML body. */
function reply(body, { status = 200, contentType } = {}) {
    const isJson = typeof body !== 'string';
    const text = isJson ? JSON.stringify(body) : body;
    return {
        ok: status >= 200 && status < 300,
        status,
        headers: { get: () => contentType || (isJson ? 'application/json' : 'text/html; charset=utf-8') },
        json: async () => JSON.parse(text),
        text: async () => text,
    };
}

/**
 * Start the app.
 *
 * Options: `url` (current path and query), `fetch` (url, options) => reply,
 * `missing` (element IDs that are not on the page) and `elements` (extra
 * elements found by class, e.g. checkboxes).
 */
function loadApp({ url = '/', fetch = async () => reply({}), missing = [], elements = [] } = {}) {
    const stores = new Map();
    const listeners = new Map();
    const byId = new Map();
    const calls = { fetch: [], ajax: [], events: [] };
    const page = { elements: [...elements], missing: new Set(missing) };

    const listen = (name, callback) => {
        if (!listeners.has(name)) listeners.set(name, []);
        listeners.get(name).push(callback);
    };
    const emit = (name, event) => (listeners.get(name) || []).forEach((callback) => callback(event));
    const getElementById = (id) => {
        if (page.missing.has(id)) return null;
        if (!byId.has(id)) byId.set(id, fakeElement({ id }));
        return byId.get(id);
    };

    const location = {
        set href(value) { this.assigned = value; },
        go(target) { [this.pathname, this.search] = [target.split('?')[0], target.includes('?') ? `?${target.split('?')[1]}` : '']; },
    };
    location.go(url);
    const history = {
        pushed: [],
        pushState(state, title, target) { this.pushed.push(target); location.go(target); },
    };

    const context = {
        document: {
            cookie: 'csrftoken=token', body: { style: {}, addEventListener() {} }, documentElement: { dataset: {} },
            createElement: () => fakeElement(),
            addEventListener: listen,
            dispatchEvent(event) { calls.events.push(event); emit(event.type, event); },
            getElementById,
            querySelector: (selector) => (selector.startsWith('#') ? getElementById(selector.slice(1)) : null),
            querySelectorAll(selector) {
                if (selector === '[id$="-games-preview"]') {
                    return [...byId.values()].filter((element) => element.id.endsWith('-games-preview'));
                }
                return page.elements.filter((element) => element.matches(selector));
            },
        },
        location, history,
        localStorage: { getItem: () => null },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        addEventListener: listen,
        CustomEvent: FakeEvent,
        URLSearchParams, console, setTimeout, clearTimeout,
        fetch: async (target, options = {}) => {
            calls.fetch.push({
                url: target,
                options,
                body: typeof options.body === 'string' ? JSON.parse(options.body) : options.body,
            });
            return fetch(target, options);
        },
        FormData: class extends Map { append(name, value) { this.set(name, value); } },
        htmx: {
            config: {},
            ajax(verb, target, options) { calls.ajax.push({ verb, url: target, ...options }); },
            process() {},
        },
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
    emit('alpine:init');

    return { stores, calls, page, history, location, emit, context, element: getElementById, store: (name) => stores.get(name) };
}

/** The text and close button that replaced a progress modal's content. */
function modalError(element) {
    assert.equal(element.children.length, 1, 'no error was rendered');
    const [text, close] = element.children[0].children;
    return { text: text.textContent, close };
}

module.exports = { fakeElement, loadApp, modalError, reply };
