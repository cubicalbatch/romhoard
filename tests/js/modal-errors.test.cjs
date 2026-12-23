const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadApp, modalError, reply } = require('./app_harness.cjs');

// How each progress modal is started, and where it shows its result.
const ACTIONS = {
    download: {
        modal: 'download-progress', content: 'download-modal-content',
        start: (app) => {
            app.store('downloadManager').openDownload({ systemSlug: 'nes', gameIds: [1, 2] });
            return app.store('downloadManager').startDownload();
        },
    },
    send: {
        modal: 'send-progress', content: 'send-progress-content',
        start: (app) => {
            app.store('downloadManager').deviceIds.send = '1';
            app.store('downloadManager').openSend({ systemSlug: 'nes', gameIds: [1] });
            return app.store('downloadManager').startSend();
        },
    },
    romset: {
        modal: 'download-progress', content: 'download-modal-content',
        start: (app) => {
            app.store('romsetPicker').open(7);
            return app.store('romsetPicker').start();
        },
    },
};

for (const [name, { modal, content, start }] of Object.entries(ACTIONS)) {
    test(`${name} renders untrusted errors as text and keeps the close action`, async () => {
        const message = '<img src=x onerror="alert(1)"> & "bad file"';
        const app = loadApp({ fetch: async () => { throw new Error(message); } });
        await start(app);

        const { text, close } = modalError(app.element(content));
        assert.equal(text, `Error: ${message}`);
        assert.ok(!app.element(content).innerHTML.includes(message), 'untrusted error was inserted as HTML');
        assert.equal(close.dataset.modalClose, modal);
        assert.equal(close.textContent, 'Close');
    });

    test(`${name} shows the server's JSON error and unlocks the modal`, async () => {
        const app = loadApp({ fetch: async () => reply({ error: 'No ROM files' }, { status: 400 }) });
        await start(app);

        assert.equal(modalError(app.element(content)).text, 'Error: No ROM files');
        assert.ok(app.store('modals').isOpen(modal));
        assert.ok(!app.store('modals').isLocked(modal), 'Escape must close the failed modal');
    });

    test(`${name} copes with an HTML error page`, async () => {
        const app = loadApp({ fetch: async () => reply('<!doctype html><h1>Forbidden</h1>', { status: 403 }) });
        await start(app);

        const { text } = modalError(app.element(content));
        assert.equal(text, 'Error: Unexpected server response (HTTP 403)');
    });

    test(`${name} shows a plain-text error body`, async () => {
        const app = loadApp({ fetch: async () => reply('No available ROMs', { status: 404 }) });
        await start(app);

        assert.equal(modalError(app.element(content)).text, 'Error: No available ROMs');
    });

    test(`${name} treats a successful HTML page as an error`, async () => {
        const app = loadApp({ fetch: async () => reply('<!doctype html><title>Login</title>') });
        await start(app);

        assert.match(modalError(app.element(content)).text, /Unexpected server response/);
    });

    test(`${name} hands a queued job to its status partial`, async () => {
        const app = loadApp({ fetch: async () => reply({ job_id: 12 }) });
        await start(app);

        assert.deepEqual(app.calls.ajax.at(-1), {
            verb: 'GET', url: `/${name === 'send' ? 'send' : 'download'}/status/12/`, target: `#${content}`,
        });
        assert.ok(app.store('modals').isLocked(modal), 'the modal stays locked while the job runs');
    });
}

test('a single-file download navigates and closes the progress modal', async () => {
    const app = loadApp({ fetch: async () => reply({ redirect_url: '/download/game/1/' }) });
    await ACTIONS.download.start(app);

    assert.equal(app.location.assigned, '/download/game/1/');
    assert.deepEqual([...app.store('modals').active], []);
});

test('a game without ROMs reports why instead of navigating to an error page', async () => {
    const app = loadApp({ fetch: async () => reply('No available ROMs', { status: 404 }) });
    await app.store('gameDownload').handle(3);

    assert.equal(app.location.assigned, undefined);
    assert.equal(app.store('toast').message, 'No available ROMs');
    assert.equal(app.store('toast').type, 'error');
});

test('the connection test shows a readable message for an HTML error page', async () => {
    const app = loadApp({ fetch: async () => reply('<h1>Server Error</h1>', { status: 500 }) });
    await app.store('transferConfig').testConnection('new');

    assert.equal(app.store('transferConfig').testStatus, 'error');
    assert.equal(app.store('transferConfig').testMessage, 'Unexpected server response (HTTP 500)');
});

test('the connection test sends the edited ROM folder only when the form has one', async () => {
    const app = loadApp({ fetch: async () => reply({ success: true }) });
    const config = app.store('transferConfig');

    await config.testConnection('5');
    assert.ok(!app.calls.fetch[0].options.body.has('root_path'), 'the send modal must keep the saved folder');

    app.context.document.querySelector = (selector) => (selector === '[name=root_path]' ? { value: 'Games/' } : null);
    await config.testConnection('5');
    assert.equal(app.calls.fetch[1].options.body.get('root_path'), 'Games/');
    assert.equal(config.testStatus, 'success');
});
