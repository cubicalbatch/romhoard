const assert = require('node:assert/strict');
const { test } = require('node:test');
const { fakeElement, loadApp, reply } = require('./app_harness.cjs');

const JOB = { fetch: async () => reply({ job_id: 1 }) };

/** Open and confirm a transfer; return the request it made. */
async function transfer(app, action, target) {
    const manager = app.store('downloadManager');
    manager.deviceIds[action] = '9';
    if (action === 'send') {
        manager.openSend(target);
        await manager.startSend();
    } else {
        manager.openDownload(target);
        await manager.startDownload();
    }
    const { url, body } = app.calls.fetch.at(-1);
    return { url, body };
}

const REQUESTS = [
    ['send', { systemSlug: 'nes', gameIds: [1, 2] }, '/library/nes/send/', { game_ids: [1, 2] }],
    ['send', { systemSlug: 'nes', romIds: [5] }, '/library/nes/send/', { rom_ids: [5] }],
    ['send', { collectionCreator: 'me', collectionSlug: 'best' }, '/collections/me/best/send/', {}],
    ['send', { collectionCreator: 'me', collectionSlug: 'best', entryIds: [3] }, '/collections/me/best/send/', { entry_ids: [3] }],
    ['send', { collectionIds: [1, 2] }, '/collections/multi-send/', { collection_ids: [1, 2] }],
    ['download', { systemSlug: 'nes', gameIds: [1, 2] }, '/library/nes/multi-download/', { game_ids: [1, 2] }],
    ['download', { collectionCreator: 'me', collectionSlug: 'best' }, '/collections/me/best/download/', {}],
    ['download', { collectionCreator: 'me', collectionSlug: 'best', entryIds: [3, 4] }, '/collections/me/best/download/', { entry_ids: [3, 4] }],
    ['download', { collectionIds: [1] }, '/collections/multi-download/', { collection_ids: [1] }],
];
for (const [action, target, url, body] of REQUESTS) {
    test(`${action} ${JSON.stringify(target)}`, async () => {
        assert.deepEqual(await transfer(loadApp(JOB), action, target), { url, body: { device_id: '9', ...body } });
    });
}

test('each open starts from a clean target', async () => {
    const app = loadApp(JOB);
    const manager = app.store('downloadManager');
    manager.openSend({ collectionCreator: 'me', collectionSlug: 'best', entryIds: [3], gameIds: [1], matchedCount: 40 });
    const request = await transfer(app, 'send', { systemSlug: 'nes', gameIds: [8] });

    assert.deepEqual(request, { url: '/library/nes/send/', body: { device_id: '9', game_ids: [8] } });
});

for (const [modal, open] of [['send', 'openSend'], ['device-picker', 'openDownload']]) {
    test(`cancelling the ${modal} modal forgets its target`, () => {
        const app = loadApp();
        const manager = app.store('downloadManager');
        const preview = app.element('send-games-preview');
        const blank = structuredClone(manager.target);

        manager[open]({ collectionCreator: 'me', collectionSlug: 'best', entryIds: [1], gameIds: [2], matchedCount: 3 });
        assert.equal(manager.target.matchedCount, 3);
        assert.ok(app.store('modals').isOpen(modal));
        manager.saveAsDefault = true;
        Object.assign(preview, { innerHTML: '<li>Old game</li>', dataset: { loaded: 'true' } });

        app.store('modals').close(modal);
        assert.deepEqual(structuredClone(manager.target), blank);
        assert.equal(manager.saveAsDefault, false);
        assert.equal(preview.innerHTML, '');
        assert.ok(!preview.dataset.loaded);
    });
}

test('sending without a device keeps the modal and its target', async () => {
    const app = loadApp();
    const manager = app.store('downloadManager');
    manager.deviceIds.send = '';
    manager.openSend({ systemSlug: 'nes', gameIds: [1] });
    await manager.startSend();

    assert.equal(app.calls.fetch.length, 0);
    assert.ok(app.store('modals').isOpen('send'));
    assert.deepEqual([...manager.target.gameIds], [1]);
    assert.equal(app.store('toast').message, 'Please select a device');
});

test('"save as default" is stored for the device that was chosen', async () => {
    const app = loadApp(JOB);
    const manager = app.store('downloadManager');
    manager.deviceIds.send = '9';
    manager.openSend({ systemSlug: 'nes', gameIds: [1] });
    manager.saveAsDefault = true;
    await manager.startSend();

    const saved = app.calls.fetch.find(({ url }) => url === '/devices/set-default/');
    assert.equal(saved.options.body.get('device_id'), '9');
});

// ---- Device pickers --------------------------------------------------------
// The send picker offers Wi-Fi devices, the download picker every device and
// "No device". Each keeps its own choice, so one never changes the other's.

test('send and download each use the device chosen in their own picker', async () => {
    const app = loadApp(JOB);
    const manager = app.store('downloadManager');
    // Default device 2 has no Wi-Fi: the send picker is not offered it.
    manager.syncDevice('download', ['1', '2'], '2');
    manager.syncDevice('send', ['1'], '');
    manager.openSend({ systemSlug: 'nes', gameIds: [1] });
    manager.syncDevice('send', ['1'], '');
    manager.deviceIds.send = '1';
    await manager.startSend();
    manager.openDownload({ systemSlug: 'nes', gameIds: [1] });
    manager.syncDevice('download', ['1', '2'], '2');
    await manager.startDownload();

    const sends = app.calls.fetch.filter(({ url }) => url.endsWith('/send/'));
    const downloads = app.calls.fetch.filter(({ url }) => url.endsWith('/multi-download/'));
    assert.equal(sends[0].body.device_id, '1');
    assert.equal(downloads[0].body.device_id, '2');
});

test('a picker keeps its choice while it offers it, else starts on the default', () => {
    const manager = loadApp().store('downloadManager');
    assert.equal(manager.syncDevice('send', ['1', '3'], '3'), '3');
    manager.deviceIds.send = '1';
    assert.equal(manager.syncDevice('send', ['1', '3'], '3'), '1');
    manager.deviceIds.send = '9'; // deleted, or no longer has Wi-Fi
    assert.equal(manager.syncDevice('send', ['1', '3'], '3'), '3');
    manager.deviceIds.send = '9';
    assert.equal(manager.syncDevice('send', ['1'], ''), '');
});

test('the download picker keeps "No device" once chosen', () => {
    const manager = loadApp().store('downloadManager');
    assert.equal(manager.syncDevice('download', ['1'], '1'), '1');
    manager.deviceIds.download = '';
    assert.equal(manager.syncDevice('download', ['1'], '1'), '');
    assert.equal(manager.deviceIds.send, null, 'the send picker is untouched');
});

test('closing a picker keeps both choices', () => {
    const app = loadApp();
    const manager = app.store('downloadManager');
    Object.assign(manager.deviceIds, { send: '1', download: '' });
    manager.openSend({ systemSlug: 'nes', gameIds: [1] });
    app.store('modals').close('send');
    manager.openDownload({ systemSlug: 'nes', gameIds: [1] });
    app.store('modals').close('device-picker');
    assert.deepEqual({ ...manager.deviceIds }, { send: '1', download: '' });
});

test('downloading without a device sends no device ID', async () => {
    const app = loadApp(JOB);
    const manager = app.store('downloadManager');
    manager.deviceIds.download = '';
    manager.openDownload({ systemSlug: 'nes', gameIds: [1, 2] });
    await manager.startDownload();
    assert.equal(app.calls.fetch[0].body.device_id, null);
});

test('the preview lists selected games, or the collection, never a stale target', async () => {
    const pending = [];
    const app = loadApp({ fetch: () => new Promise((resolve) => pending.push(resolve)) });
    const manager = app.store('downloadManager');
    const preview = app.element('send-games-preview');

    manager.openSend({ collectionCreator: 'me', collectionSlug: 'best', matchedCount: 2 });
    const first = manager.loadGamePreview('send-games-preview');
    assert.deepEqual(app.calls.fetch[0].body, { collection_creator: 'me', collection_slug: 'best' });

    app.store('modals').close('send');
    manager.openSend({ collectionCreator: 'me', collectionSlug: 'best', entryIds: [4], gameIds: [7] });
    const second = manager.loadGamePreview('send-games-preview');
    assert.deepEqual(app.calls.fetch[1].body, { game_ids: [7] });

    pending[1](reply('<li>Selected</li>'));
    await second;
    pending[0](reply('<li>Whole collection</li>'));
    await first;
    assert.equal(preview.innerHTML, '<li>Selected</li>');
});

test('a failed preview shows a message, not the error page', async () => {
    const app = loadApp({ fetch: async () => reply('<h1>Server Error</h1>', { status: 500 }) });
    app.store('downloadManager').openSend({ systemSlug: 'nes', gameIds: [1] });
    await app.store('downloadManager').loadGamePreview('send-games-preview');
    assert.match(app.element('send-games-preview').innerHTML, /Failed to load games/);
});

// ---- Targets built from the checked rows --------------------------------

function pageWithSelection(config, checkboxClass, rows) {
    const elements = rows.map((dataset) => fakeElement({ classes: [checkboxClass], dataset }));
    const app = loadApp({ ...JOB, elements });
    app.store('selection').configure({ checkboxClass, ...config });
    for (const checkbox of elements) {
        checkbox.checked = true;
        app.emit('change', { target: checkbox });
    }
    return app;
}

const ENTRY_CONFIG = { itemType: 'entry', collection: { creator: 'me', slug: 'best' } };

test('selected collection entries send exactly those entries', async () => {
    const app = pageWithSelection(ENTRY_CONFIG, 'entry-checkbox', [
        { entryId: '10', gameId: '1', isMatched: 'true' },
        { entryId: '11', gameId: '2', isMatched: 'true' },
        { entryId: '12', gameId: '', isMatched: 'false' },
    ]);
    const manager = app.store('downloadManager');
    assert.equal(app.store('selection').matchedCount, 2);
    manager.sendSelected();
    assert.equal(manager.target.matchedCount, 2);
    manager.deviceIds.send = '9';
    await manager.startSend();

    assert.equal(app.calls.fetch.at(-1).url, '/collections/me/best/send/');
    assert.deepEqual(app.calls.fetch.at(-1).body.entry_ids, [10, 11, 12]);

    manager.downloadSelected();
    await manager.startDownload();
    assert.equal(app.calls.fetch.at(-1).url, '/collections/me/best/download/');
    assert.deepEqual(app.calls.fetch.at(-1).body.entry_ids, [10, 11, 12]);
});

test('entries without ROMs cannot be sent or downloaded', () => {
    const app = pageWithSelection(ENTRY_CONFIG, 'entry-checkbox', [{ entryId: '12', gameId: '', isMatched: 'false' }]);
    app.store('downloadManager').sendSelected();
    app.store('downloadManager').downloadSelected();
    assert.deepEqual([...app.store('modals').active], []);
});

test('selected collections are combined into one transfer', async () => {
    const app = pageWithSelection({ itemType: 'collection' }, 'collection-checkbox', [{ collectionId: '4' }, { collectionId: '5' }]);
    const manager = app.store('downloadManager');
    // A collection card's own Send button was used before.
    manager.openSend({ collectionCreator: 'me', collectionSlug: 'best', matchedCount: 3 });
    app.store('modals').close('send');
    manager.sendSelected();
    manager.deviceIds.send = '9';
    await manager.startSend();
    assert.equal(app.calls.fetch.at(-1).url, '/collections/multi-send/');
    assert.deepEqual(app.calls.fetch.at(-1).body.collection_ids, [4, 5]);
});

test('games of different systems are refused before the modal opens', () => {
    const app = pageWithSelection({ itemType: 'game' }, 'game-checkbox', [
        { gameId: '1', gameName: 'A', systemSlug: 'nes' },
        { gameId: '2', gameName: 'B', systemSlug: 'snes' },
    ]);
    app.store('downloadManager').sendSelected();
    assert.deepEqual([...app.store('modals').active], []);
    assert.match(app.store('toast').message, /different systems/);
});

test('one selected game downloads directly, several open the device picker', () => {
    const rows = [{ gameId: '1', gameName: 'A', systemSlug: 'nes' }, { gameId: '2', gameName: 'B', systemSlug: 'nes' }];
    const one = pageWithSelection({ itemType: 'game' }, 'game-checkbox', rows.slice(0, 1));
    one.store('downloadManager').downloadSelected();
    assert.equal(one.calls.fetch[0].url, '/download/game/1/?picker=1');
    assert.deepEqual([...one.store('modals').active], []);

    const two = pageWithSelection({ itemType: 'game' }, 'game-checkbox', rows);
    two.store('downloadManager').downloadSelected();
    assert.deepEqual([...two.store('modals').active], ['device-picker']);
    assert.equal(two.store('downloadManager').target.systemSlug, 'nes');
    assert.equal(two.store('downloadManager').target.matchedCount, 2);
});
