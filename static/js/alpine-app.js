// Alpine.js stores and configurations for RomHoard
if (window.htmx) {
    // HTMX settles (snapshots at swap, restores after) the attributes listed in
    // attributesToSettle. "style" is included by default, which clobbers inline
    // styles Alpine's x-show sets on elements between insertion and settle — e.g.
    // a swap would strip display:none from modal overlays, flashing them open.
    // The app uses no HTMX style-based swap transitions, so drop "style" so
    // Alpine-managed inline styles survive swaps.
    htmx.config.attributesToSettle = ['class', 'width', 'height'];
    // Back to a URL that hx-push-url added reloads that page from the server.
    // A restored DOM snapshot would hold what Alpine had already rendered into
    // it (x-for/x-if copies), which Alpine would then render a second time.
    htmx.config.historyCacheSize = 0;
    htmx.config.refreshOnHistoryMiss = true;
}

/** URL path of a collection's page (`/collections/<creator>/<slug>/`). */
function collectionUrl(creator, slug) {
    return `/collections/${encodeURIComponent(creator)}/${encodeURIComponent(slug)}/`;
}

/** Everything a send or download acts on. Exactly one kind of ID list is used. */
function emptyTransferTarget() {
    return {
        systemSlug: null,       // games/ROMs of one system
        gameIds: [],            // also lists the games for the preview
        romIds: [],
        collectionCreator: null, // one collection, all entries or `entryIds`
        collectionSlug: null,
        entryIds: null,         // null: every entry of the collection
        collectionIds: [],      // several collections at once
        matchedCount: 0,        // games shown in the modal's summary
    };
}

/** Toast text for a bulk add, completed by a link to the collection. */
function bulkAddMessage(added, skipped) {
    const games = (count) => `${count} game${count === 1 ? '' : 's'}`;
    if (added === 0) return `Nothing new to add, ${games(skipped)} already in `;
    const already = skipped > 0 ? ` (${skipped} already there)` : '';
    return `Added ${games(added)}${already} to `;
}

document.addEventListener('alpine:init', () => {
    // Modal store. Every open and close announces itself with a bubbling
    // `modal-opened` / `modal-closed` event on document ({ detail: { id } }),
    // so templates can listen with `@modal-opened.window`.
    Alpine.store('modals', {
        active: [],
        locked: new Set(),

        lock(id) {
            this.locked.add(id);
        },

        unlock(id) {
            this.locked.delete(id);
        },

        isLocked(id) {
            return this.locked.has(id);
        },

        open(id) {
            const modal = document.getElementById(`modal-${id}`);
            if (!modal) {
                console.warn(`Modal "modal-${id}" not found`);
                return;
            }
            modal.classList.remove('hidden');
            modal.classList.add('flex');
            document.body.style.overflow = 'hidden';
            if (!this.active.includes(id)) {
                this.active.push(id);
            }
            this._announce('modal-opened', id);
        },

        // Also releases a modal that HTMX already removed from the page, so a
        // swapped-away dialog never leaves the page scroll-locked.
        close(id) {
            const modal = document.getElementById(`modal-${id}`);
            if (modal) {
                modal.classList.add('hidden');
                modal.classList.remove('flex');
            }
            this.active = this.active.filter(m => m !== id);
            this.locked.delete(id);
            if (this.active.length === 0) {
                document.body.style.overflow = 'auto';
            }
            this._announce('modal-closed', id);
        },

        closeAll() {
            [...this.active].forEach(id => this.close(id));
        },

        isOpen(id) {
            return this.active.includes(id);
        },

        _announce(name, id) {
            document.dispatchEvent(new CustomEvent(name, { bubbles: true, detail: { id } }));
        }
    });

    // Selection store: the checked items of a list, kept across pages and
    // HTMX swaps. Desktop and mobile layouts each render a checkbox per item,
    // so one ID can have several checkboxes; they always agree.
    Alpine.store('selection', {
        items: new Map(),   // id -> { gameId, gameName, systemSlug, isMatched }
        config: null,
        totalBytes: 0,
        estimateStatus: 'idle', // 'idle' | 'loading' | 'done'
        _estimateTimer: null,
        _estimateReqId: 0,

        configure(config) {
            this.config = config;
            this.items = new Map();
            this.totalBytes = 0;
            this.estimateStatus = 'idle';
            clearTimeout(this._estimateTimer);
            this._estimateReqId++;
        },

        checkboxes() {
            const cls = this.config?.checkboxClass;
            return cls ? Array.from(document.querySelectorAll(`.${cls}`)) : [];
        },

        idOf(checkbox) {
            return parseInt(checkbox.dataset[`${this.config.itemType}Id`], 10);
        },

        // What the item's checkbox tells about it; read once, when it is
        // selected, so other pages' items need no DOM.
        metaOf(checkbox) {
            const { gameId, gameName, systemSlug, isMatched } = checkbox.dataset;
            return {
                gameId: parseInt(gameId, 10) || null,
                gameName: gameName || null,
                systemSlug: systemSlug || null,
                isMatched: isMatched !== 'false',
            };
        },

        /** Select or deselect the items behind `checkboxes`. */
        set(checkboxes, selected) {
            for (const checkbox of checkboxes) {
                const id = this.idOf(checkbox);
                if (Number.isNaN(id)) continue;
                if (selected) {
                    this.items.set(id, this.metaOf(checkbox));
                } else {
                    this.items.delete(id);
                }
            }
            this.updateUI();
        },

        remove(ids) {
            ids.forEach(id => this.items.delete(id));
            this.updateUI();
        },

        has(id) {
            return this.items.has(id);
        },

        clear() {
            this.items = new Map();
            this.updateUI();
        },

        getIds() {
            return Array.from(this.items.keys());
        },

        get size() {
            return this.items.size;
        },

        // Selected items that have ROMs in the library (only collection
        // entries can lack them).
        get matchedCount() {
            return Array.from(this.items.values()).filter(meta => meta.isMatched).length;
        },

        getMeta(id) {
            return this.items.get(id);
        },

        /** Reflect the selection in the page, then refresh the size estimate. */
        updateUI() {
            this.restoreCheckboxes();
            if (!this.config?.estimateUrl) return;
            if (this.items.size === 0) {
                clearTimeout(this._estimateTimer);
                this._estimateReqId++;
                this.totalBytes = 0;
                this.estimateStatus = 'idle';
                this._renderSize();
            } else {
                this._scheduleEstimate();
            }
        },

        /** Check the boxes of selected items, e.g. after HTMX swapped a page in. */
        restoreCheckboxes() {
            if (!this.config) return;
            const pageIds = new Set();
            for (const checkbox of this.checkboxes()) {
                const id = this.idOf(checkbox);
                pageIds.add(id);
                checkbox.checked = this.has(id);
            }

            const { countId, toolbarId, selectAllId, onUpdate } = this.config;
            const countEl = countId && document.getElementById(countId);
            if (countEl) {
                const count = this.size;
                const itemType = this.config.itemType || 'item';
                const label = itemType === 'entry'
                    ? (count === 1 ? 'entry' : 'entries')
                    : (count === 1 ? itemType : `${itemType}s`);
                countEl.textContent = `${count} ${label} selected`;
            }

            const toolbar = toolbarId && document.getElementById(toolbarId);
            if (toolbar) toolbar.classList.toggle('visible', this.size > 0);

            const selectAll = selectAllId && document.getElementById(selectAllId);
            if (selectAll) {
                const selectedOnPage = [...pageIds].filter(id => this.has(id)).length;
                selectAll.checked = pageIds.size > 0 && selectedOnPage === pageIds.size;
                selectAll.indeterminate = selectedOnPage > 0 && selectedOnPage < pageIds.size;
            }

            if (onUpdate) onUpdate(this);
            this._renderSize();
        },

        _renderSize() {
            const el = document.getElementById(this.config?.sizeId || 'selection-size');
            if (!el) return;
            if (this.items.size === 0) {
                el.textContent = '';
                el.classList.add('hidden');
                return;
            }
            el.classList.remove('hidden');
            el.textContent = this.estimateStatus === 'loading'
                ? '…'
                : `≈ ${formatBytes(this.totalBytes)}`;
        },

        _scheduleEstimate() {
            clearTimeout(this._estimateTimer);
            this.estimateStatus = 'loading';
            this._renderSize();
            this._estimateTimer = setTimeout(() => this._fetchEstimate(), 300);
        },

        async _fetchEstimate() {
            if (!this.config?.estimateUrl || this.items.size === 0) return;
            const reqId = ++this._estimateReqId;
            try {
                const data = await postJson(this.config.estimateUrl, {
                    ids: this.getIds(),
                    item_type: this.config.itemType
                });
                if (reqId !== this._estimateReqId) return; // stale response
                this.totalBytes = data.total_bytes || 0;
            } catch (error) {
                // keep the last estimate
            }
            if (reqId !== this._estimateReqId) return;
            this.estimateStatus = 'done';
            this._renderSize();
        }
    });

    // Transfer config store
    Alpine.store('transferConfig', {
        deviceId: null,  // device whose settings are loaded (null: none/new device)
        type: 'ftp',
        host: '',
        port: '',
        user: '',
        password: '',
        anonymous: false,
        pathPrefix: '',
        testStatus: 'idle',
        testMessage: '',

        reset() {
            this.deviceId = null;
            this.type = 'ftp';
            this.host = '';
            this.port = '';
            this.user = '';
            this.password = '';
            this.anonymous = false;
            this.pathPrefix = '';
            this.testStatus = 'idle';
            this.testMessage = '';
        },

        // Fill from the transfer form's data-* attributes (strings, already
        // HTML-decoded by the browser), e.g. load($el.dataset).
        load(data) {
            this.reset();
            this.deviceId = data.deviceId || null;
            this.type = data.type || 'ftp';
            this.host = data.host || '';
            this.port = data.port || '';
            this.user = data.user || '';
            this.password = data.password || '';
            this.anonymous = data.anonymous === 'true';
            this.pathPrefix = data.pathPrefix || '';
        },

        async testConnection(deviceId) {
            this.testStatus = 'testing';
            this.testMessage = '';

            const formData = new FormData();
            formData.append('csrfmiddlewaretoken', getCsrfToken());
            formData.append('device_id', deviceId);
            formData.append('transfer_type', this.type);
            formData.append('transfer_host', this.host);
            formData.append('transfer_port', this.port);
            formData.append('transfer_user', this.user);
            formData.append('transfer_password', this.password);
            formData.append('transfer_anonymous', this.anonymous);
            formData.append('transfer_path_prefix', this.pathPrefix);
            // The device form may hold an unsaved ROM folder; the send modal
            // has none, so the server uses the saved one.
            const rootPath = document.querySelector('[name=root_path]');
            if (rootPath) formData.append('root_path', rootPath.value);

            try {
                const data = await readJson(await fetch('/devices/test-connection/', {
                    method: 'POST',
                    body: formData
                }));
                if (!data.success) throw new Error(data.error || data.message || 'Connection failed');
                this.testStatus = 'success';
                this.testMessage = data.message || 'Connection successful!';
            } catch (error) {
                this.testStatus = 'error';
                this.testMessage = error.message;
            }
        },

        // Settings to save with a send to `deviceId`. Empty unless that device's
        // form has loaded, so a send never saves defaults or another device's settings.
        getPayload(deviceId) {
            if (this.deviceId === null || String(this.deviceId) !== String(deviceId)) return {};
            return {
                transfer_type: this.type,
                transfer_host: this.host,
                transfer_port: this.port,
                transfer_user: this.user,
                transfer_password: this.password,
                transfer_anonymous: this.anonymous,
                transfer_path_prefix: this.pathPrefix
            };
        }
    });

    // Download manager store: the one place that knows what the send modal
    // (`send`) and the download modal (`device-picker`) act on. Every page
    // opens them through openSend()/openDownload(), or sendSelected()/
    // downloadSelected() for the checked rows; closing either modal forgets
    // the target.
    Alpine.store('downloadManager', {
        // The device chosen in each modal's picker ('' for none, null before
        // the picker loaded). Each modal keeps its own, so choosing a device
        // to send to never changes the one to download for, nor the reverse.
        deviceIds: { send: null, download: null },
        saveAsDefault: false,
        target: emptyTransferTarget(),

        /**
         * Start the `action` picker ('send' or 'download') on a device it
         * offers: its earlier choice, else `defaultId` ('' for none). Only
         * the download picker offers "No device", so it keeps that choice.
         * Returns the device ID.
         */
        syncDevice(action, offeredIds, defaultId) {
            const current = this.deviceIds[action];
            const offered = current !== null && (
                offeredIds.map(String).includes(String(current))
                || (action === 'download' && current === '')
            );
            if (!offered) this.deviceIds[action] = defaultId ? String(defaultId) : '';
            return this.deviceIds[action];
        },

        setTarget(target = {}) {
            this.target = {
                ...emptyTransferTarget(),
                matchedCount: target.gameIds?.length || 0,
                ...target,
            };
            document.querySelectorAll('[id$="-games-preview"]').forEach(el => {
                el.innerHTML = '';
                delete el.dataset.loaded;
            });
        },

        reset() {
            this.setTarget();
            this.saveAsDefault = false;
        },

        openSend(target) {
            this.setTarget(target);
            Alpine.store('modals').open('send');
        },

        openDownload(target) {
            this.setTarget(target);
            Alpine.store('modals').open('device-picker');
        },

        // Target for the selection store's checked items, or null (after
        // telling the user why) when they cannot travel as one request.
        selectionTarget() {
            const selection = Alpine.store('selection');
            const ids = selection.getIds();
            if (ids.length === 0) return null;
            const itemType = selection.config?.itemType;

            if (itemType === 'collection') return { collectionIds: ids };

            if (itemType === 'entry') {
                const { creator, slug } = selection.config.collection;
                const gameIds = [...new Set(ids
                    .map(id => selection.getMeta(id))
                    .filter(meta => meta.isMatched && meta.gameId)
                    .map(meta => meta.gameId))];
                if (gameIds.length === 0) return null;
                return { collectionCreator: creator, collectionSlug: slug, entryIds: ids, gameIds };
            }

            const systems = new Set(ids.map(id => selection.getMeta(id).systemSlug));
            if (systems.size > 1) {
                Alpine.store('toast').show(
                    'Selected games are from different systems. Please select games from only one system at a time.',
                    'error', 5000
                );
                return null;
            }
            return { systemSlug: [...systems][0], gameIds: ids };
        },

        sendSelected() {
            const target = this.selectionTarget();
            if (target) this.openSend(target);
        },

        downloadSelected() {
            const selection = Alpine.store('selection');
            if (selection.config?.itemType === 'game' && selection.size === 1) {
                Alpine.store('gameDownload').handle(selection.getIds()[0]);
                return;
            }
            const target = this.selectionTarget();
            if (target) this.openDownload(target);
        },

        /** Endpoint and JSON body that send or download the current target. */
        requestFor(action) {
            const t = this.target;
            if (t.collectionSlug) {
                return {
                    url: `${collectionUrl(t.collectionCreator, t.collectionSlug)}${action}/`,
                    body: t.entryIds ? { entry_ids: t.entryIds } : {},
                };
            }
            if (t.collectionIds.length) {
                return { url: `/collections/multi-${action}/`, body: { collection_ids: t.collectionIds } };
            }
            return {
                url: `/library/${encodeURIComponent(t.systemSlug)}/${action === 'send' ? 'send' : 'multi-download'}/`,
                body: t.romIds.length ? { rom_ids: t.romIds } : { game_ids: t.gameIds },
            };
        },

        // Fetch and display the games a transfer includes
        async loadGamePreview(targetId) {
            const element = document.getElementById(targetId);
            if (!element || element.dataset.loaded) return;
            const target = this.target;
            const body = target.gameIds.length
                ? { game_ids: target.gameIds }
                : { collection_creator: target.collectionCreator, collection_slug: target.collectionSlug };

            let html;
            try {
                const response = await fetch('/preview-games/', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken() },
                    body: JSON.stringify(body)
                });
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                html = await response.text();
            } catch (error) {
                html = '<p class="text-[var(--color-text-muted)] text-sm">Failed to load games</p>';
            }
            if (this.target !== target) return; // the modal moved on to another target
            element.innerHTML = html;
            element.dataset.loaded = 'true';
        },

        async saveDefault(deviceId) {
            try {
                const formData = new FormData();
                formData.append('device_id', deviceId);
                await fetch('/devices/set-default/', {
                    method: 'POST',
                    headers: { 'X-CSRFToken': getCsrfToken() },
                    body: formData
                });
            } catch (error) {
                console.error('Failed to save default device:', error);
            }
        },

        // Leave the picker modal for the progress modal. Returns the request
        // for the target, taken before closing the picker clears it.
        _confirm(action, pickerId) {
            const { url, body } = this.requestFor(action);
            const deviceId = this.deviceIds[action] || null;
            if (this.saveAsDefault && deviceId) this.saveDefault(deviceId);
            Alpine.store('modals').close(pickerId);
            return { url, body: { device_id: deviceId, ...body } };
        },

        async startDownload() {
            const request = this._confirm('download', 'device-picker');
            await this.runJob({
                modal: 'download-progress',
                contentId: 'download-modal-content',
                message: 'Preparing download...',
                statusUrl: jobId => `/download/status/${jobId}/`,
                ...request,
            });
        },

        async startSend() {
            if (!this.deviceIds.send) {
                Alpine.store('toast').show('Please select a device', 'error');
                return;
            }
            const transferConfig = Alpine.store('transferConfig').getPayload(this.deviceIds.send);
            const { url, body } = this._confirm('send', 'send');
            await this.runJob({
                modal: 'send-progress',
                contentId: 'send-progress-content',
                message: 'Preparing to send...',
                statusUrl: jobId => `/send/status/${jobId}/`,
                url,
                body: { ...transferConfig, ...body },
            });
        },

        // Show a locked progress modal, POST the job, then hand over to the
        // job's status partial (which polls and unlocks when it ends).
        async runJob({ modal, contentId, message, statusUrl, url, body }) {
            const modals = Alpine.store('modals');
            const content = document.getElementById(contentId);
            modals.open(modal);
            modals.lock(modal);
            if (content) content.innerHTML = spinnerHtml(message);

            try {
                const data = await postJson(url, body);
                if (data.redirect_url) {
                    window.location.href = data.redirect_url;
                    modals.close(modal);
                } else if (data.job_id) {
                    htmx.ajax('GET', statusUrl(data.job_id), { target: `#${contentId}` });
                } else {
                    throw new Error('Invalid response from server');
                }
            } catch (error) {
                showModalError(content, error.message, modal);
                modals.unlock(modal);
            }
        }
    });

    // Romset picker store
    Alpine.store('romsetPicker', {
        romsetId: null,

        open(romsetId) {
            this.romsetId = romsetId;
            const content = document.getElementById('romset-download-modal-content');
            if (content) content.innerHTML = `<div class="retro-modal-body p-12">${spinnerHtml()}</div>`;
            Alpine.store('modals').open('romset-download');
            htmx.ajax('GET', `/download/romset/${romsetId}/picker/`, { target: '#romset-download-modal-content' });
        },

        close() {
            Alpine.store('modals').close('romset-download');
        },

        async start() {
            this.close();
            await Alpine.store('downloadManager').runJob({
                modal: 'download-progress',
                contentId: 'download-modal-content',
                message: 'Preparing files...',
                statusUrl: jobId => `/download/status/${jobId}/`,
                url: `/download/romset/${this.romsetId}/start/`,
                body: {},
            });
        }
    });

    // Game download store
    Alpine.store('gameDownload', {
        // Multi-file ROM sets open the file picker; anything else downloads.
        async handle(gameId) {
            const url = `/download/game/${gameId}/`;
            try {
                const response = await fetch(`${url}?picker=1`);
                if (!response.ok) throw new Error(await errorMessage(response));
                if (response.headers.get('content-type')?.includes('application/json')) {
                    const data = await response.json();
                    const romsetId = data.picker_url?.match(/\/romset\/(\d+)\//)?.[1];
                    if (romsetId) {
                        Alpine.store('romsetPicker').open(romsetId);
                        return;
                    }
                }
                // The reply is the file itself: stop reading it and let the
                // browser download it properly.
                response.body?.cancel();
                window.location.href = url;
            } catch (error) {
                Alpine.store('toast').show(error.message, 'error', 5000);
            }
        }
    });

    // Toast notification store
    Alpine.store('toast', {
        message: '',
        type: 'success',
        visible: false,
        timeout: null,
        link: null,
        linkText: null,

        // `link`/`linkText` render as a link right after `message`.
        show(message, type = 'success', duration = 3000, link = null, linkText = null) {
            if (this.timeout) clearTimeout(this.timeout);

            this.message = message;
            this.type = type;
            this.link = link;
            this.linkText = linkText;
            this.visible = true;

            this.timeout = setTimeout(() => {
                this.visible = false;
            }, duration);
        },

        hide() {
            this.visible = false;
            if (this.timeout) clearTimeout(this.timeout);
        }
    });

    // Search filters store for the filtered lists: the library (global mode),
    // one system's games and one collection's entries. The browser URL is the
    // source of truth: every change pushes a URL, and the list is loaded from
    // that URL's query string, which Back/Forward restore the same way.
    Alpine.store('searchFilters', {
        query: '',
        // Multi-select: arrays of {slug, name} objects
        systems: [],
        genres: [],
        ratingOp: '',
        ratingMin: null,
        ratingMax: null,

        // Single-system mode (for game list page)
        singleSystemMode: false,
        fixedSystem: null,      // { slug, name }
        targetContainer: '#system-grid-container',

        // Collection mode (for collection detail page)
        collectionMode: false,
        collectionCreator: null,
        collectionSlug: null,
        matchStatus: 'all',     // 'all' | 'in_library' | 'not_in_library'

        // Sort state (for collection mode)
        sort: 'position',
        order: 'asc',

        configure(opts = {}) {
            this.singleSystemMode = false;
            this.fixedSystem = null;
            this.collectionMode = false;
            this.collectionCreator = null;
            this.collectionSlug = null;
            this.targetContainer = '#system-grid-container';

            if (opts.collection) {
                this.collectionMode = true;
                this.collectionCreator = opts.creator;
                this.collectionSlug = opts.collection;
                this.targetContainer = opts.target || '#collection-entries-container';
            } else if (opts.singleSystem) {
                this.singleSystemMode = true;
                this.fixedSystem = { slug: opts.singleSystem, name: opts.systemName || opts.singleSystem };
                this.targetContainer = opts.target || '#game-table-container';
            }

            this._resetFilters();
            this.sort = 'position';
            this.order = 'asc';
        },

        _resetFilters() {
            this.query = '';
            this.systems = [];
            this.genres = [];
            this.ratingOp = '';
            this.ratingMin = null;
            this.ratingMax = null;
            this.matchStatus = 'all';
        },

        // ---- Where the list lives ------------------------------------------

        /** Browser URL of the filtered page, without query. */
        get pageUrl() {
            if (this.collectionMode) return collectionUrl(this.collectionCreator, this.collectionSlug);
            if (this.singleSystemMode) return `/library/${encodeURIComponent(this.fixedSystem.slug)}/`;
            return '/search/';
        },

        /** URL that renders just the list for a query string. */
        get listUrl() {
            return this.collectionMode || this.singleSystemMode ? `${this.pageUrl}search/` : '/search/';
        },

        /** True on the library page, where the nav search box searches in place. */
        get onLibraryPage() {
            return !this.collectionMode && !this.singleSystemMode
                && Boolean(document.querySelector(this.targetContainer));
        },

        // ---- Filter state ----------------------------------------------------

        // A rating filter counts once it is complete: an operator and a
        // minimum, plus a maximum for a range.
        get hasRating() {
            const filled = (value) => value !== null && value !== undefined && value !== '';
            return Boolean(this.ratingOp) && filled(this.ratingMin)
                && (this.ratingOp !== 'between' || filled(this.ratingMax));
        },

        get ratingLabel() {
            if (!this.hasRating) return '';
            if (this.ratingOp === 'between') return `Rating ${this.ratingMin}-${this.ratingMax}`;
            const symbol = { gte: '\u2265', lte: '\u2264', eq: '=' }[this.ratingOp] || this.ratingOp;
            return `Rating ${symbol} ${this.ratingMin}`;
        },

        get activeFilterCount() {
            // In single-system mode the system is fixed, so it does not count
            const systemCount = this.singleSystemMode ? 0 : this.systems.length;
            const statusCount = (this.collectionMode && this.matchStatus !== 'all') ? 1 : 0;
            return systemCount + this.genres.length + (this.hasRating ? 1 : 0) + statusCount;
        },

        hasActiveFilters() {
            return Boolean(this.query.trim()) || this.activeFilterCount > 0;
        },

        // Drag-and-drop saves positions, which only means something while the
        // whole collection shows in its own order.
        get canReorder() {
            return this.collectionMode && this.sort === 'position' && this.order === 'asc'
                && !this.hasActiveFilters();
        },

        // Get system param for genre dropdown (single system or multi-select)
        getSystemParam() {
            if (this.singleSystemMode && this.fixedSystem) {
                return this.fixedSystem.slug;
            }
            return this.systems.map(s => s.slug).join(',');
        },

        setSort(sort, defaultOrder = 'asc') {
            if (this.sort === sort) {
                this.order = this.order === 'asc' ? 'desc' : 'asc';
            } else {
                this.sort = sort;
                this.order = defaultOrder;
            }
            this.search();
        },

        setMatchStatus(status) {
            this.matchStatus = status;
            this.search();
        },

        clearMatchStatus() {
            this.matchStatus = 'all';
        },

        toggleSystem(slug, name) {
            const idx = this.systems.findIndex(s => s.slug === slug);
            if (idx >= 0) {
                this.systems.splice(idx, 1);
            } else {
                this.systems.push({ slug, name });
            }
            this.search();
        },

        toggleGenre(slug, name) {
            const idx = this.genres.findIndex(g => g.slug === slug);
            if (idx >= 0) {
                this.genres.splice(idx, 1);
            } else {
                this.genres.push({ slug, name });
            }
            this.search();
        },

        hasSystem(slug) {
            return this.systems.some(s => s.slug === slug);
        },

        hasGenre(slug) {
            return this.genres.some(g => g.slug === slug);
        },

        removeSystem(slug) {
            const idx = this.systems.findIndex(s => s.slug === slug);
            if (idx >= 0) this.systems.splice(idx, 1);
            this.search();
        },

        removeGenre(slug) {
            const idx = this.genres.findIndex(g => g.slug === slug);
            if (idx >= 0) this.genres.splice(idx, 1);
            this.search();
        },

        clearRating() {
            this.ratingOp = '';
            this.ratingMin = null;
            this.ratingMax = null;
            this.search();
        },

        clearAll() {
            this._resetFilters();
            this.search();
        },

        // ---- URLs --------------------------------------------------------------

        // System, genre and rating params (also used to count filter options)
        _filterParams() {
            const params = new URLSearchParams();
            if (!this.singleSystemMode && this.systems.length) {
                params.set('system', this.systems.map(s => s.slug).join(','));
            }
            if (this.genres.length) params.set('genre', this.genres.map(g => g.slug).join(','));
            if (this.hasRating) {
                params.set('rating_op', this.ratingOp);
                params.set('rating_min', this.ratingMin);
                if (this.ratingOp === 'between') params.set('rating_max', this.ratingMax);
            }
            return params;
        },

        // Query string for the current filters. Page size (and, outside
        // collections, the sort the server keeps) carry over from the URL;
        // only the page restarts.
        toParams() {
            const current = new URLSearchParams(window.location.search);
            const params = new URLSearchParams();
            const kept = this.collectionMode ? ['page_size'] : ['page_size', 'sort', 'order'];
            for (const key of kept) {
                if (current.has(key)) params.set(key, current.get(key));
            }
            if (this.query.trim()) params.set('q', this.query.trim());
            for (const [key, value] of this._filterParams()) params.set(key, value);
            if (this.collectionMode) {
                if (this.matchStatus !== 'all') params.set('status', this.matchStatus);
                if (this.sort !== 'position' || this.order !== 'asc') {
                    params.set('sort', this.sort);
                    params.set('order', this.order);
                }
            }
            return params;
        },

        /** Filter-option dropdown URL ('systems' or 'genres'). */
        optionsUrl(kind) {
            return this.collectionMode ? `${this.pageUrl}filter-options/${kind}/` : `/filter-options/${kind}/`;
        },

        /** Load a dropdown's options, counted under the other active filters. */
        loadOptions(kind, search, target) {
            const params = new URLSearchParams({ q: search || '' });
            if (this.query.trim()) params.set('search_query', this.query.trim());
            for (const [key, value] of this._filterParams()) {
                if (key !== (kind === 'systems' ? 'system' : 'genre')) params.set(key, value);
            }
            if (kind === 'genres' && this.singleSystemMode) params.set('system', this.fixedSystem.slug);
            htmx.ajax('GET', `${this.optionsUrl(kind)}?${params}`, { target, swap: 'innerHTML' });
        },

        // ---- Loading -----------------------------------------------------------

        /** Read the filters from the browser URL (without loading anything). */
        readUrl() {
            const params = new URLSearchParams(window.location.search);
            const slugs = (name) => (params.get(name) || '').split(',').filter(Boolean);
            this.query = params.get('q') || '';
            this.systems = this.singleSystemMode ? [] : slugs('system').map(slug => ({ slug, name: slug }));
            this.genres = slugs('genre').map(slug => ({ slug, name: slug }));
            this.ratingOp = params.get('rating_op') || '';
            this.ratingMin = params.get('rating_min') || null;
            this.ratingMax = params.get('rating_max') || null;
            if (this.collectionMode) {
                this.matchStatus = params.get('status') || 'all';
                this.sort = params.get('sort') || 'position';
                this.order = params.get('order') || 'asc';
            }
            this._loadNames('systems');
            this._loadNames('genres');
        },

        /** Page load: read the URL, and filter the list if the server did not. */
        fromUrl() {
            this.readUrl();
            if (this.hasActiveFilters()) this.load();
        },

        /** Back/Forward: show the filters and list of the URL we arrived at. */
        restoreFromUrl() {
            if (!document.querySelector(this.targetContainer)) return;
            this.readUrl();
            this.load();
        },

        // URLs carry only slugs; fetch the names to label the chips.
        async _loadNames(kind) {
            const items = this[kind];
            if (items.length === 0) return;
            try {
                const response = await fetch(`${this.optionsUrl(kind)}?selected=${encodeURIComponent(items.map(i => i.slug).join(','))}`);
                const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
                const names = new Map(Array.from(doc.querySelectorAll('[data-slug]'), el => [el.dataset.slug, el.dataset.name]));
                this[kind] = this[kind].map(item => ({ slug: item.slug, name: names.get(item.slug) || item.name }));
            } catch (error) {
                // keep showing slugs
            }
        },

        /** Load the list for the browser URL's query string. */
        load({ scroll = false } = {}) {
            return htmx.ajax('GET', this.listUrl + window.location.search, {
                target: this.targetContainer,
                swap: scroll ? 'innerHTML show:top' : 'innerHTML'
            });
        },

        /** Go to a URL of this list without reloading the page. */
        visit(url, options) {
            if (url !== window.location.pathname + window.location.search) {
                window.history.pushState({}, '', url);
            }
            return this.load(options);
        },

        search() {
            const query = this.toParams().toString();
            const home = this.collectionMode || this.singleSystemMode ? this.pageUrl : '/';
            return this.visit(query ? `${this.pageUrl}?${query}` : home);
        },

        /** The nav search box on the library page: search in place, keeping the filters. */
        searchFor(query) {
            if (query.trim() === this.query.trim()) return;
            this.query = query;
            this.search();
        },

        // Sort and page links load in place, keeping the selection. Clicks
        // that open a new tab or window stay normal.
        followLink(event) {
            const link = event.target.closest('a[href]');
            if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            this.visit(link.getAttribute('href'), { scroll: true });
        },

        setPageSize(size) {
            const params = new URLSearchParams(window.location.search);
            params.set('page_size', size);
            params.delete('page');
            this.visit(`${window.location.pathname}?${params}`, { scroll: true });
        }
    });

    // Hub votes store - tracks which collections user has voted for (client-side only)
    Alpine.store('hubVotes', {
        voted: new Set(),

        init() {
            this.refreshFromCookie();
        },

        refreshFromCookie() {
            this.voted.clear();
            const cookie = document.cookie
                .split('; ')
                .find(row => row.startsWith('hub_votes='));
            if (cookie) {
                try {
                    const encoded = cookie.split('=')[1];
                    const decoded = decodeURIComponent(encoded);
                    const slugs = JSON.parse(decoded);
                    if (Array.isArray(slugs)) {
                        slugs.forEach(slug => this.voted.add(slug));
                    }
                } catch (e) {
                    // Invalid cookie format, ignore
                }
            }
        },

        has(slug) {
            return this.voted.has(slug);
        },

        add(slug) {
            this.voted.add(slug);
        },

        remove(slug) {
            this.voted.delete(slug);
        }
    });

    // Initialize hub votes on page load
    Alpine.store('hubVotes').init();

    // Collection picker store: the "Add to Collection" modals for one game
    // (`add-to-collection`) and for the selected games (`bulk-add-to-collection`).
    Alpine.store('collectionPicker', {
        selectedCreator: null,
        selectedSlug: null,
        selectedName: null,
        notes: '',
        games: [],          // [{ game_name, system_slug }]
        onAdded: null,

        reset() {
            this.selectedCreator = null;
            this.selectedSlug = null;
            this.selectedName = null;
            this.notes = '';
            this.games = [];
            this.onAdded = null;
        },

        /** Open the single-game modal; `onAdded(data)` runs after a successful add. */
        openForGame({ gameName, systemSlug }, onAdded = null) {
            this.reset();
            this.games = [{ game_name: gameName, system_slug: systemSlug }];
            this.onAdded = onAdded;
            Alpine.store('modals').open('add-to-collection');
            this._loadPicker('add-to-collection-content', { game_name: gameName, system_slug: systemSlug });
        },

        /** Open the bulk modal for the selected games, on every page. */
        openForSelection() {
            const selection = Alpine.store('selection');
            if (selection.size === 0) return;
            this.reset();
            this.games = selection.getIds()
                .map(id => selection.getMeta(id))
                .filter(meta => meta.gameName && meta.systemSlug)
                .map(meta => ({ game_name: meta.gameName, system_slug: meta.systemSlug }));
            Alpine.store('modals').open('bulk-add-to-collection');
            // The games only mark collections that already hold all of them;
            // a long list would exceed the server's request line limit.
            const games = JSON.stringify(this.games);
            this._loadPicker('bulk-add-collection-content', games.length <= 2000 ? { games } : {});
        },

        _loadPicker(targetId, params) {
            const query = new URLSearchParams(params).toString();
            htmx.ajax('GET', `/collections/picker/${query ? `?${query}` : ''}`, { target: `#${targetId}`, swap: 'innerHTML' });
        },

        _chosenCollectionUrl() {
            if (!this.selectedCreator || !this.selectedSlug) {
                Alpine.store('toast').show('Please select a collection', 'error');
                return null;
            }
            return collectionUrl(this.selectedCreator, this.selectedSlug);
        },

        async addSingle() {
            const url = this._chosenCollectionUrl();
            const [game] = this.games;
            if (!url || !game) return;

            const formData = new FormData();
            formData.append('game_name', game.game_name);
            formData.append('system_slug', game.system_slug);
            formData.append('notes', this.notes);

            try {
                const data = await readJson(await fetch(`${url}entries/add/`, {
                    method: 'POST',
                    headers: { 'X-CSRFToken': getCsrfToken() },
                    body: formData
                }));
                const onAdded = this.onAdded;
                Alpine.store('modals').close('add-to-collection');
                Alpine.store('toast').show('Added to ', 'success', 5000, url, data.collection_name);
                this.reset();
                if (onAdded) onAdded(data);
            } catch (error) {
                Alpine.store('toast').show(error.message, 'error', 5000);
            }
        },

        async addBulk() {
            const url = this._chosenCollectionUrl();
            if (!url) return;

            try {
                const data = await postJson(`${url}entries/bulk-add/`, { games: this.games });
                Alpine.store('modals').close('bulk-add-to-collection');
                Alpine.store('toast').show(
                    bulkAddMessage(data.added, data.skipped), 'success', 5000, url, data.collection_name
                );
                Alpine.store('selection').clear();
                this.reset();
            } catch (error) {
                Alpine.store('toast').show(error.message, 'error', 5000);
            }
        }
    });

    // Progress modals and pickers start over whenever they close.
    document.addEventListener('modal-closed', (e) => {
        if (e.detail.id === 'send' || e.detail.id === 'device-picker') {
            Alpine.store('downloadManager').reset();
        }
    });
});

// Global keyboard handler for Escape key
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && window.Alpine && Alpine.store('modals')?.active.length > 0) {
        const topModal = Alpine.store('modals').active.slice(-1)[0];
        if (!Alpine.store('modals').isLocked(topModal)) {
            Alpine.store('modals').close(topModal);
        }
    }
});

// Re-check selected items after HTMX swaps part of their list.
// Use document instead of document.body since this script may load before body exists
document.addEventListener('htmx:afterSwap', (e) => {
    if (!window.Alpine) return;
    const selection = Alpine.store('selection');
    const container = selection?.config?.containerIdForSwap
        && document.getElementById(selection.config.containerIdForSwap);
    if (container && (e.detail.target === container || container.contains(e.target))) {
        selection.restoreCheckboxes();
    }
});

// Selection checkbox event delegation
document.addEventListener('change', (e) => {
    if (!window.Alpine) return;
    const selection = Alpine.store('selection');
    const { checkboxClass, selectAllId } = selection?.config || {};
    if (checkboxClass && e.target.matches(`.${checkboxClass}`)) {
        selection.set([e.target], e.target.checked);
    } else if (selectAllId && e.target.id === selectAllId) {
        selection.set(selection.checkboxes(), e.target.checked);
    }
});

// Clear selection button click handler
document.addEventListener('click', (e) => {
    if (!window.Alpine) return;
    const selection = Alpine.store('selection');
    if (!selection?.config?.clearBtnId) return;

    if (e.target.closest(`#${selection.config.clearBtnId}`)) {
        selection.clear();
    }
});

// data-modal-open / data-modal-close click handlers
document.addEventListener('click', (e) => {
    if (!window.Alpine) return;
    const opener = e.target.closest('[data-modal-open]');
    if (opener) Alpine.store('modals').open(opener.dataset.modalOpen);
    const closer = e.target.closest('[data-modal-close]');
    if (closer) Alpine.store('modals').close(closer.dataset.modalClose);
});
