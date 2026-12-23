const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadApp } = require('./app_harness.cjs');

test('closing a modal whose element is gone still releases the page', () => {
    const app = loadApp();
    const modals = app.store('modals');
    modals.open('delete-path');
    modals.lock('delete-path');
    assert.equal(app.context.document.body.style.overflow, 'hidden');

    app.page.missing.add('modal-delete-path'); // HTMX swapped the modal away
    modals.close('delete-path');

    assert.deepEqual([...modals.active], []);
    assert.ok(!modals.isLocked('delete-path'));
    assert.equal(app.context.document.body.style.overflow, 'auto');
    assert.equal(app.calls.events.at(-1).type, 'modal-closed');
});

test('the page stays scroll-locked while another modal is open', () => {
    const app = loadApp();
    const modals = app.store('modals');
    modals.open('first');
    modals.open('second');
    modals.close('second');
    assert.equal(app.context.document.body.style.overflow, 'hidden');
    modals.close('first');
    assert.equal(app.context.document.body.style.overflow, 'auto');
});

test('modal events bubble so `.window` listeners in templates receive them', () => {
    const app = loadApp();
    app.store('modals').open('send');
    app.store('modals').close('send');
    assert.deepEqual(
        app.calls.events.map(({ type, bubbles, detail }) => [type, bubbles, detail.id]),
        [['modal-opened', true, 'send'], ['modal-closed', true, 'send']]
    );
});

test('Escape closes the top modal unless it is locked', () => {
    const app = loadApp();
    const modals = app.store('modals');
    modals.open('send');
    modals.open('send-progress');
    modals.lock('send-progress');
    app.emit('keydown', { key: 'Escape' });
    assert.deepEqual([...modals.active], ['send', 'send-progress']);
    modals.unlock('send-progress');
    app.emit('keydown', { key: 'Escape' });
    assert.deepEqual([...modals.active], ['send']);
});
