const assert = require('node:assert/strict');
const { test } = require('node:test');
const { fakeElement, loadApp, reply } = require('./app_harness.cjs');

// Every game renders twice: once in the desktop table, once as a mobile card.
function gameCheckboxes(...games) {
    return games.flatMap(([id, name, system = 'nes']) => [0, 1].map(() => fakeElement({
        classes: ['game-checkbox'],
        dataset: { gameId: String(id), gameName: name, systemSlug: system },
    })));
}

function gamePage(...games) {
    const app = loadApp({ elements: gameCheckboxes(...games) });
    app.store('selection').configure({
        itemType: 'game', checkboxClass: 'game-checkbox', selectAllId: 'select-all',
        countId: 'selection-count', toolbarId: 'selection-toolbar', containerIdForSwap: 'game-table-container',
    });
    app.click = (checkbox, checked = true) => {
        checkbox.checked = checked;
        app.emit('change', { target: checkbox });
    };
    app.swap = (...next) => {
        app.page.elements = gameCheckboxes(...next);
        const container = app.element('game-table-container');
        app.emit('htmx:afterSwap', { target: container, detail: { target: container } });
    };
    return app;
}

test('checking one layout\'s checkbox checks its twin and counts the game once', () => {
    const app = gamePage([1, 'Metroid'], [2, 'Zelda']);
    app.click(app.page.elements[0]);

    assert.deepEqual(app.page.elements.map((cb) => cb.checked), [true, true, false, false]);
    assert.equal(app.store('selection').size, 1);
    assert.equal(app.element('selection-count').textContent, '1 game selected');
    assert.ok(app.element('selection-toolbar').classList.contains('visible'));

    app.click(app.page.elements[1], false); // deselect through the other layout
    assert.deepEqual(app.page.elements.map((cb) => cb.checked), [false, false, false, false]);
    assert.equal(app.store('selection').size, 0);
    assert.ok(!app.element('selection-toolbar').classList.contains('visible'));
});

test('select all reflects the games on the page, not the number of checkboxes', () => {
    const app = gamePage([1, 'Metroid'], [2, 'Zelda']);
    const selectAll = app.element('select-all');

    app.click(app.page.elements[0]);
    assert.equal(selectAll.checked, false);
    assert.equal(selectAll.indeterminate, true);

    app.click(app.page.elements[3]);
    assert.equal(selectAll.checked, true);
    assert.equal(selectAll.indeterminate, false);

    app.click(selectAll, false);
    assert.equal(app.store('selection').size, 0);
    app.click(selectAll, true);
    assert.deepEqual([...app.store('selection').getIds()], [1, 2]);
});

test('games selected on another page stay selected and are added to the collection', async () => {
    const app = gamePage([1, 'Metroid'], [2, 'Zelda']);
    app.click(app.page.elements[0]);
    app.swap([3, 'Kirby'], [4, 'Contra']);
    assert.equal(app.element('select-all').checked, false);
    app.click(app.page.elements[0]);
    app.swap([1, 'Metroid'], [2, 'Zelda']);

    assert.deepEqual(app.page.elements.map((cb) => cb.checked), [true, true, false, false]);
    const picker = app.store('collectionPicker');
    picker.openForSelection();
    Object.assign(picker, { selectedCreator: 'me', selectedSlug: 'best' });
    await picker.addBulk();

    assert.equal(app.calls.fetch.at(-1).url, '/collections/me/best/entries/bulk-add/');
    assert.deepEqual(app.calls.fetch.at(-1).body, { games: [
        { game_name: 'Metroid', system_slug: 'nes' },
        { game_name: 'Kirby', system_slug: 'nes' },
    ] });
});

test('search results select all per page and keep every page\'s games once', () => {
    // The library page: its Select all is part of the results it swaps.
    const app = loadApp({ elements: gameCheckboxes([1, 'Metroid'], [2, 'Zelda', 'snes']) });
    app.store('selection').configure({
        itemType: 'game', checkboxClass: 'game-checkbox', selectAllId: 'select-all',
        countId: 'selection-count', toolbarId: 'selection-toolbar', containerIdForSwap: 'system-grid-container',
    });
    const selectAll = app.element('select-all');
    const swap = (...games) => {
        app.page.elements = gameCheckboxes(...games);
        Object.assign(selectAll, { checked: false, indeterminate: false }); // fresh results markup
        const container = app.element('system-grid-container');
        app.emit('htmx:afterSwap', { target: container, detail: { target: container } });
    };
    selectAll.checked = true;
    app.emit('change', { target: selectAll });
    swap([3, 'Kirby'], [1, 'Metroid']); // page 2 repeats a game
    assert.equal(selectAll.indeterminate, true);
    selectAll.checked = true;
    app.emit('change', { target: selectAll });
    swap([1, 'Metroid'], [2, 'Zelda', 'snes']);

    assert.equal(selectAll.checked, true);
    assert.deepEqual([...app.store('selection').getIds()], [1, 2, 3]);
    assert.equal(app.element('selection-count').textContent, '3 games selected');
});

test('a large bulk selection still loads the picker within the request line limit', () => {
    const games = Array.from({ length: 150 }, (_, i) => [i + 1, `A Rather Long Game Title ${i}`]);
    const app = gamePage(...games);
    app.click(app.element('select-all'), true);
    app.store('collectionPicker').openForSelection();

    assert.equal(app.calls.ajax.at(-1).target, '#bulk-add-collection-content');
    assert.ok(app.calls.ajax.at(-1).url.length < 4000);
});

const TOASTS = [
    [{ added: 5, skipped: 0 }, 'Added 5 games to '],
    [{ added: 1, skipped: 0 }, 'Added 1 game to '],
    [{ added: 5, skipped: 2 }, 'Added 5 games (2 already there) to '],
    [{ added: 0, skipped: 3 }, 'Nothing new to add, 3 games already in '],
];
for (const [counts, message] of TOASTS) {
    test(`bulk add of ${JSON.stringify(counts)} reads "${message}My Collection"`, async () => {
        const app = loadApp({ fetch: async () => reply({ success: true, collection_name: 'My Collection', ...counts }) });
        const picker = app.store('collectionPicker');
        Object.assign(picker, { selectedCreator: 'me', selectedSlug: 'best' });
        await picker.addBulk();

        const toast = app.store('toast');
        assert.equal(toast.message, message);
        assert.equal(toast.linkText, 'My Collection');
        assert.equal(toast.link, '/collections/me/best/');
    });
}

test('adding one game posts its notes, links the collection and reports errors', async () => {
    const app = loadApp({ fetch: async () => reply({ success: true, collection_name: 'Best' }) });
    const picker = app.store('collectionPicker');
    let refreshed = 0;
    picker.openForGame({ gameName: "Kirby's", systemSlug: 'nes' }, () => { refreshed += 1; });
    Object.assign(picker, { selectedCreator: 'me', selectedSlug: 'best', notes: 'co-op' });
    await picker.addSingle();

    assert.deepEqual([...app.calls.fetch[0].options.body], [['game_name', "Kirby's"], ['system_slug', 'nes'], ['notes', 'co-op']]);
    assert.equal(app.store('toast').message, 'Added to ');
    assert.equal(app.store('toast').linkText, 'Best');
    assert.equal(refreshed, 1);

    const failing = loadApp({ fetch: async () => reply({ error: 'Entry already exists' }, { status: 400 }) });
    failing.store('collectionPicker').openForGame({ gameName: 'Kirby', systemSlug: 'nes' });
    Object.assign(failing.store('collectionPicker'), { selectedCreator: 'me', selectedSlug: 'best' });
    await failing.store('collectionPicker').addSingle();
    assert.equal(failing.store('toast').message, 'Entry already exists');
    assert.ok(failing.store('modals').isOpen('add-to-collection'), 'the dialog stays open after an error');

    const plain = loadApp({ fetch: async () => reply('Entry already exists in collection', { status: 400 }) });
    plain.store('collectionPicker').openForGame({ gameName: 'Kirby', systemSlug: 'nes' });
    Object.assign(plain.store('collectionPicker'), { selectedCreator: 'me', selectedSlug: 'best' });
    await plain.store('collectionPicker').addSingle();
    assert.equal(plain.store('toast').message, 'Entry already exists in collection');
});

test('opening the picker clears the previous choice and notes', () => {
    const app = loadApp();
    const picker = app.store('collectionPicker');
    Object.assign(picker, { selectedCreator: 'me', selectedSlug: 'best', notes: 'old notes' });
    picker.openForGame({ gameName: 'Q&A', systemSlug: 'nes' });

    assert.equal(picker.notes, '');
    assert.equal(picker.selectedSlug, null);
    assert.equal(app.calls.ajax.at(-1).url, '/collections/picker/?game_name=Q%26A&system_slug=nes');
});
