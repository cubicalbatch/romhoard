const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadApp } = require('./app_harness.cjs');

const NES = { slug: 'nes', name: 'NES' };

function libraryPage(url, options = {}) {
    const app = loadApp({ url });
    app.store('searchFilters').configure(options);
    app.context.RomHoard.initBase('token');
    return app;
}

test('a library search pushes /search/ and loads the same query', () => {
    const app = libraryPage('/');
    const filters = app.store('searchFilters');
    filters.query = 'R&B 100%';
    filters.toggleSystem('nes', 'NES');

    assert.deepEqual(app.history.pushed, ['/search/?q=R%26B+100%25&system=nes']);
    assert.equal(app.calls.ajax.at(-1).url, '/search/?q=R%26B+100%25&system=nes');
    assert.equal(app.calls.ajax.at(-1).target, '#system-grid-container');

    filters.clearAll();
    assert.equal(app.history.pushed.at(-1), '/');
    assert.equal(app.calls.ajax.at(-1).url, '/search/');
});

test('changing a filter keeps sort and page size but restarts at page one', () => {
    const app = libraryPage('/library/nes/?sort=rating&order=desc&page_size=100&page=3', { singleSystem: 'nes', target: '#game-table-container' });
    const filters = app.store('searchFilters');
    filters.readUrl();
    filters.toggleGenre('puzzle', 'Puzzle');

    assert.equal(app.history.pushed.at(-1), '/library/nes/?page_size=100&sort=rating&order=desc&genre=puzzle');
    assert.equal(app.calls.ajax.at(-1).url, '/library/nes/search/?page_size=100&sort=rating&order=desc&genre=puzzle');
});

test('collection searches keep the page size and sorting', () => {
    const app = libraryPage('/collections/me/best/?page_size=50', { collection: 'best', creator: 'me' });
    const filters = app.store('searchFilters');
    filters.readUrl();
    filters.setSort('name');
    assert.equal(app.history.pushed.at(-1), '/collections/me/best/?page_size=50&sort=name&order=asc');
    filters.setMatchStatus('in_library');
    assert.equal(app.history.pushed.at(-1), '/collections/me/best/?page_size=50&status=in_library&sort=name&order=asc');
    filters.setSort('position');
    assert.equal(app.history.pushed.at(-1), '/collections/me/best/?page_size=50&status=in_library');
});

test('Back restores the filters and results of the previous URL', () => {
    const app = libraryPage('/');
    const filters = app.store('searchFilters');
    filters.query = 'mario';
    filters.search();
    filters.toggleGenre('puzzle', 'Puzzle');

    app.location.go('/search/?q=mario');
    app.emit('popstate', { state: {} });
    assert.equal(filters.query, 'mario');
    assert.deepEqual([...filters.genres], []);
    assert.equal(app.calls.ajax.at(-1).url, '/search/?q=mario');

    app.location.go('/');
    app.emit('popstate', { state: null });
    assert.equal(filters.query, '');
    assert.equal(app.calls.ajax.at(-1).url, '/search/', 'the unfiltered grid has to come back too');
    assert.equal(app.history.pushed.length, 2, 'going back must not add history entries');
});

test('Back restores the page of a paginated list', () => {
    const app = libraryPage('/library/nes/?page=2', { singleSystem: 'nes', target: '#game-table-container' });
    app.emit('popstate', { state: {} });
    assert.equal(app.calls.ajax.at(-1).url, '/library/nes/search/?page=2');
    assert.equal(app.calls.ajax.at(-1).target, '#game-table-container');
});

test('Back on a page without a filtered list loads nothing', () => {
    const app = loadApp({ url: '/scan/', missing: ['system-grid-container'] });
    app.context.RomHoard.initBase('token');
    app.emit('popstate', { state: null });
    assert.equal(app.calls.ajax.length, 0);
});

test('Back leaves entries pushed by HTMX to HTMX, which reloads the page', () => {
    const app = libraryPage('/');
    app.emit('popstate', { state: { htmx: true } });
    assert.equal(app.calls.ajax.length, 0);
    // Restoring a DOM snapshot would duplicate what Alpine rendered into it.
    assert.equal(app.context.htmx.config.historyCacheSize, 0);
    assert.equal(app.context.htmx.config.refreshOnHistoryMiss, true);
});

test('sort and page links load in place; modified clicks open normally', () => {
    const app = libraryPage('/library/nes/', { singleSystem: 'nes', target: '#game-table-container' });
    const filters = app.store('searchFilters');
    const link = { getAttribute: () => '/library/nes/?page=2' };
    const click = (keys = {}) => {
        const event = { target: { closest: () => link }, prevented: false, preventDefault() { this.prevented = true; }, ...keys };
        filters.followLink(event);
        return event.prevented;
    };
    assert.equal(click({ ctrlKey: true }), false);
    assert.equal(click({ metaKey: true }), false);
    assert.equal(app.calls.ajax.length, 0);
    assert.equal(click(), true);
    assert.equal(app.calls.ajax[0].url, '/library/nes/search/?page=2');
    assert.deepEqual(app.history.pushed, ['/library/nes/?page=2']);

    filters.setPageSize('100');
    assert.equal(app.history.pushed.at(-1), '/library/nes/?page_size=100');
});

test('the nav search keeps the library filters and skips unchanged queries', () => {
    const app = libraryPage('/');
    const filters = app.store('searchFilters');
    filters.systems = [NES];
    assert.ok(filters.onLibraryPage);
    filters.searchFor('zelda');
    assert.equal(app.calls.ajax.at(-1).url, '/search/?q=zelda&system=nes');
    filters.searchFor('zelda ');
    assert.equal(app.calls.ajax.length, 1);

    const other = loadApp({ url: '/devices/', missing: ['system-grid-container'] });
    assert.ok(!other.store('searchFilters').onLibraryPage);
});

test('an incomplete rating range is neither counted, labelled nor sent', () => {
    const app = libraryPage('/');
    const filters = app.store('searchFilters');
    Object.assign(filters, { ratingOp: 'between', ratingMin: '85', ratingMax: null });
    assert.equal(filters.activeFilterCount, 0);
    assert.equal(filters.ratingLabel, '');
    assert.ok(!filters.hasActiveFilters());
    assert.equal(filters.toParams().toString(), '');

    filters.ratingMax = '95';
    assert.equal(filters.activeFilterCount, 1);
    assert.equal(filters.ratingLabel, 'Rating 85-95');
    assert.equal(filters.toParams().toString(), 'rating_op=between&rating_min=85&rating_max=95');

    filters.ratingOp = 'gte';
    assert.equal(filters.ratingLabel, 'Rating \u2265 85');
});

test('filter options are requested with every other filter, URL-encoded', () => {
    const app = libraryPage('/');
    const filters = app.store('searchFilters');
    Object.assign(filters, { query: 'a&b', systems: [NES], genres: [{ slug: 'rpg', name: 'RPG' }], ratingOp: 'gte', ratingMin: 70 });

    filters.loadOptions('systems', 'x&y#', '#system-options');
    let url = new URL(app.calls.ajax.at(-1).url, 'http://x');
    assert.equal(url.pathname, '/filter-options/systems/');
    assert.deepEqual(Object.fromEntries(url.searchParams), { q: 'x&y#', search_query: 'a&b', genre: 'rpg', rating_op: 'gte', rating_min: '70' });
    assert.equal(app.calls.ajax.at(-1).target, '#system-options');

    filters.configure({ singleSystem: 'snes' });
    filters.loadOptions('genres', '', '#genre-options');
    url = new URL(app.calls.ajax.at(-1).url, 'http://x');
    assert.equal(url.pathname, '/filter-options/genres/');
    assert.equal(url.searchParams.get('system'), 'snes');

    filters.configure({ collection: 'best', creator: 'me' });
    filters.loadOptions('systems', '', '#collection-system-options');
    assert.match(app.calls.ajax.at(-1).url, /^\/collections\/me\/best\/filter-options\/systems\//);
});

test('entries can only be reordered in their own order, unfiltered', () => {
    const app = libraryPage('/collections/me/best/', { collection: 'best', creator: 'me' });
    const filters = app.store('searchFilters');
    assert.ok(filters.canReorder);
    filters.order = 'desc';
    assert.ok(!filters.canReorder);
    Object.assign(filters, { sort: 'name', order: 'asc' });
    assert.ok(!filters.canReorder);
    Object.assign(filters, { sort: 'position', query: 'kirby' });
    assert.ok(!filters.canReorder);
});

test('the sortable list is rebuilt after each swap and saves one ID per card', async () => {
    const app = libraryPage('/collections/me/best/', { collection: 'best', creator: 'me' });
    const instances = new Map();
    app.context.Sortable = class {
        constructor(list, options) { instances.set(list, options); }
        static get(list) { return instances.get(list); }
    };
    const entryList = (...ids) => ({ querySelectorAll: (selector) => {
        assert.equal(selector, '.entry-card[data-entry-id]', 'checkboxes carry data-entry-id as well');
        return ids.map((id) => ({ dataset: { entryId: String(id) } }));
    } });
    let list = entryList(1, 2);
    const getElementById = app.context.document.getElementById;
    app.context.document.getElementById = (id) => (id === 'entries-list' ? list : getElementById(id));

    app.context.RomHoard.initEntryReordering('/reorder/');
    assert.equal(instances.get(list).disabled, false);

    list = entryList(4, 3);
    app.emit('htmx:afterSwap', { target: list, detail: { target: list } });
    await instances.get(list).onEnd();
    assert.equal(app.calls.fetch.at(-1).url, '/reorder/');
    assert.deepEqual(app.calls.fetch.at(-1).body, { order: [4, 3] });

    app.store('searchFilters').sort = 'name';
    list = entryList(5);
    app.emit('htmx:afterSwap', { target: list, detail: { target: list } });
    assert.equal(instances.get(list).disabled, true);
});
