/**
 * RomHoard Pure Utilities
 * Only pure functions and initialization code
 */

function getCsrfToken() {
    const match = document.cookie.match(/(^|;)\s*csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[2]) : '';
}

function spinnerHtml(message = '') {
    const messageHtml = message ? `<p class="mt-4">${message}</p>` : '';
    return `<div class="text-center">
        <div class="animate-spin h-8 w-8 border-4 border-[var(--color-primary)] border-t-transparent rounded-full mx-auto"></div>
        ${messageHtml}
    </div>`;
}

function showModalError(container, message, modalId) {
    if (!container) return;
    const wrapper = document.createElement('div');
    wrapper.className = 'p-6 text-center';
    const text = document.createElement('p');
    text.className = 'retro-result-error mb-4';
    // Server errors can contain filenames or remote responses. Render them as
    // text so they can never introduce markup or event handlers.
    text.textContent = `Error: ${message}`;
    const close = document.createElement('button');
    close.className = 'retro-btn';
    close.dataset.modalClose = modalId;
    close.textContent = 'Close';
    wrapper.append(text, close);
    container.replaceChildren(wrapper);
}

function initNavHighlight() {
    const currentPath = window.location.pathname;
    // Support both desktop (.retro-nav-btn) and mobile (.retro-nav-btn-mobile) nav links
    document.querySelectorAll('.retro-nav-btn, .retro-nav-btn-mobile').forEach(link => {
        const href = link.getAttribute('href');
        if (href === '/' && currentPath === '/') {
            link.classList.add('active');
        } else if (href === '/' && ['/library/', '/games/', '/search/'].some(prefix => currentPath.startsWith(prefix))) {
            link.classList.add('active');
        } else if (href !== '/' && currentPath.startsWith(href)) {
            link.classList.add('active');
        }
    });
}

function initBase(csrfToken) {
    initNavHighlight();
    initGlobalSearch();
    if (csrfToken) {
        document.body.addEventListener('htmx:configRequest', function(event) {
            event.detail.headers['X-CSRFToken'] = csrfToken;
        });
    }
}

/**
 * Back/Forward on a filtered list (library search, a system's games, a
 * collection) restore the filters and results of the URL arrived at. The nav
 * search box searches in place through Alpine (see base.html). Entries that
 * hx-push-url added are HTMX's: it reloads those pages.
 */
function initGlobalSearch() {
    window.addEventListener('popstate', (event) => {
        if (event.state?.htmx) return;
        window.Alpine?.store('searchFilters')?.restoreFromUrl();
    });
}

/** Short plain-text body of a failed reply, else a generic message. */
async function errorMessage(response) {
    const text = (await response.text()).trim();
    if (text && text.length <= 200 && !text.includes('<')) return text;
    return `Unexpected server response (HTTP ${response.status})`;
}

/**
 * Decode a JSON endpoint's reply, or throw an Error whose message can be shown.
 * Endpoints answer errors as {"error": ...}; proxies, CSRF failures and
 * crashes answer with HTML, which must not surface as a JSON syntax error.
 */
async function readJson(response) {
    if (response.headers.get('content-type')?.includes('application/json')) {
        const data = await response.json();
        if (response.ok) return data;
        throw new Error(data?.error || data?.message || `Unexpected server response (HTTP ${response.status})`);
    }
    throw new Error(await errorMessage(response));
}

/** POST a JSON body with the CSRF token and decode the JSON reply (see readJson). */
async function postJson(url, body = {}) {
    return readJson(await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken() },
        body: JSON.stringify(body)
    }));
}

/**
 * Drag-and-drop ordering of a collection's entries (SortableJS). HTMX
 * replaces the list on every filter, sort and page change, so the Sortable is
 * rebuilt after each swap, enabled only while reordering makes sense.
 */
function initEntryReordering(url) {
    const bind = () => {
        const list = document.getElementById('entries-list');
        if (!list || Sortable.get(list)) return;
        new Sortable(list, {
            handle: '.drag-handle',
            draggable: '.entry-card',
            animation: 150,
            disabled: !Alpine.store('searchFilters').canReorder,
            onEnd: async () => {
                // Checkboxes carry data-entry-id too; count each card once.
                const order = Array.from(
                    list.querySelectorAll('.entry-card[data-entry-id]'),
                    card => parseInt(card.dataset.entryId, 10)
                );
                try {
                    await postJson(url, { order });
                } catch (error) {
                    Alpine.store('toast').show(`Order not saved: ${error.message}`, 'error', 5000);
                }
            }
        });
    };
    bind();
    document.addEventListener('htmx:afterSwap', bind);
}

function autoTriggerDownload(linkId) {
    const link = document.getElementById(linkId);
    if (link && !link.dataset.triggered) {
        link.dataset.triggered = 'true';
        setTimeout(function() {
            window.location.href = link.href;
        }, 500);
    }
}

/**
 * Format bytes as a human-readable size estimate.
 * Uses decimal units: MB by default, switching to GB when >= 1000 MB.
 */
function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '0 MB';
    const mb = bytes / 1000000;
    if (mb >= 1000) return (mb / 1000).toFixed(2) + ' GB';
    if (mb >= 1) return (mb >= 10 ? Math.round(mb) : mb.toFixed(1)) + ' MB';
    return Math.max(1, Math.round(bytes / 1000)) + ' KB';
}

/**
 * Theme handling for dark mode.
 * Persists the choice in localStorage so it survives refresh/relaunch, follows
 * the OS preference while in 'system' mode, and syncs across tabs. The initial
 * data-theme is set by an inline head script (FOUC prevention); this API powers
 * the toggle button and live updates. Stored value: 'light' | 'dark' | 'system'.
 */
const Theme = {
    KEY: 'romhoard:theme',
    VALID: ['light', 'dark', 'system'],

    get() {
        return this.VALID.includes(localStorage.getItem(this.KEY)) ? localStorage.getItem(this.KEY) : 'system';
    },

    set(theme) {
        if (!this.VALID.includes(theme)) theme = 'system';
        localStorage.setItem(this.KEY, theme);
        this.apply();
        return theme;
    },

    /** The theme actually shown right now ('light' or 'dark'). */
    resolve() {
        const t = this.get();
        if (t === 'system') {
            return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
        }
        return t;
    },

    /** Binary toggle based on whichever theme is currently displayed. */
    toggle() {
        return this.set(this.resolve() === 'dark' ? 'light' : 'dark');
    },

    apply() {
        document.documentElement.dataset.theme = this.resolve();
    },

    init() {
        this.apply();
        // Follow OS preference while in 'system' mode
        window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
            if (this.get() === 'system') this.apply();
        });
        // Keep tabs in sync
        window.addEventListener('storage', (e) => {
            if (e.key === this.KEY) this.apply();
        });
    }
};

// Attach listeners once on load (FOUC script already set the initial theme).
Theme.init();

// Export to window for Alpine stores
window.getCsrfToken = getCsrfToken;
window.spinnerHtml = spinnerHtml;
window.showModalError = showModalError;
window.readJson = readJson;
window.postJson = postJson;
window.errorMessage = errorMessage;
window.formatBytes = formatBytes;
window.Theme = Theme;

// Export RomHoard namespace for templates
window.RomHoard = {
    initBase,
    autoTriggerDownload,
    getCsrfToken,
    readJson,
    postJson,
    initEntryReordering,
    formatBytes,
    theme: Theme
};
