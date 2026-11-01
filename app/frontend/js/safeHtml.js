/* Safe rendering of untrusted text (model replies, history, scraped titles) for innerHTML sinks.
 * Every Markdown -> HTML conversion in the app goes through renderMarkdown(): marked + DOMPurify.
 * The page can call pywebview.api.*, so unsanitized HTML here would be code execution on the desktop.
 */
(function () {
    'use strict';

    // http(s), mailto/tel, in-page anchors and inline raster images only; never javascript:, file:, vbscript:.
    const SAFE_URI = /^(?:(?:https?|mailto|tel):|#|data:image\/(?:png|jpe?g|gif|webp);base64,)/i;

    const PURIFY_CONFIG = {
        ALLOWED_URI_REGEXP: SAFE_URI,
        FORBID_TAGS: ['style', 'iframe', 'frame', 'frameset', 'object', 'embed', 'form', 'input',
            'button', 'textarea', 'select', 'option', 'link', 'meta', 'base', 'svg', 'math'],
        FORBID_ATTR: ['style', 'srcset', 'formaction', 'action', 'xlink:href'],
    };

    let hooksInstalled = false;

    function plainTextHtml(text) {
        const esc = typeof window.escapeHtml === 'function'
            ? window.escapeHtml(text)
            : String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        return esc.replace(/\n/g, '<br>');
    }

    function installHooks(purify) {
        if (hooksInstalled || !purify.addHook) return;
        // Clicks are routed by the app's link handler (open_external_link); no opener access either way.
        purify.addHook('afterSanitizeAttributes', (node) => {
            if (node.tagName === 'A' && node.hasAttribute('href')) {
                node.setAttribute('rel', 'noopener noreferrer');
            }
        });
        hooksInstalled = true;
    }

    function sanitizeHtml(html) {
        const purify = window.DOMPurify;
        if (!purify || typeof purify.sanitize !== 'function') {
            console.warn('[safeHtml] DOMPurify unavailable; rendering as plain text');
            return null;
        }
        installHooks(purify);
        return purify.sanitize(String(html), PURIFY_CONFIG);
    }

    function renderMarkdown(text) {
        const raw = text == null ? '' : String(text);
        if (!raw) return '';
        let html = null;
        try {
            if (window.marked && typeof window.marked.parse === 'function') {
                html = window.marked.parse(raw);
            }
        } catch (err) {
            console.warn('[safeHtml] Markdown parse failed; using plain text', err);
            html = null;
        }
        if (html == null) return plainTextHtml(raw);
        const clean = sanitizeHtml(html);
        return clean == null ? plainTextHtml(raw) : clean;
    }

    function isSafeUrl(url) {
        return SAFE_URI.test(String(url || '').trim());
    }

    function isExternalHttpUrl(url) {
        return /^https?:\/\//i.test(String(url || '').trim());
    }

    // Corrupt localStorage values must never break rendering (chat list, pins, archive).
    function safeJsonParse(raw, fallback) {
        if (raw == null || raw === '') return fallback;
        try {
            const value = JSON.parse(raw);
            return value == null ? fallback : value;
        } catch (err) {
            console.warn('[safeHtml] Ignoring corrupt JSON value', err);
            return fallback;
        }
    }

    window.IgniteSafeHtml = { renderMarkdown, sanitizeHtml, plainTextHtml, isSafeUrl, isExternalHttpUrl, safeJsonParse, SAFE_URI };
    window.renderMarkdown = renderMarkdown;
    window.safeJsonParse = safeJsonParse;
    window.safeJsonArray = (raw) => {
        const value = safeJsonParse(raw, []);
        return Array.isArray(value) ? value : [];
    };
})();
